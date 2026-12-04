"""策略、脱敏、版本兼容和加密的单元测试。"""

from __future__ import annotations

from app.agent.context import AgentContext
from app.agent.policies import PolicyEngine
from app.config import Settings
from app.k8s.redaction import redact_obj, redact_text, sanitize_secret_resource
from app.k8s.versioning import (
    is_supported,
    normalize_kind,
    parse_minor,
    pick_resource,
    support_level,
)
from app.security import KubeconfigCipher


def _context(**overrides) -> AgentContext:
    """构造一个默认 operator 上下文，测试可按需覆盖字段。"""
    values = dict(
        user_id=1,
        username="alice",
        role="operator",
        cluster_id=1,
        cluster_name="test",
        environment="dev",
        thread_id="t1",
        run_id="r1",
        read_only=False,
        allowed_namespaces=["team-a"],
        protected_namespaces=["kube-system"],
    )
    values.update(overrides)
    return AgentContext(**values)


def test_version_parsing_and_support() -> None:
    """验证 1.20+ 版本解析和支持级别。"""
    assert parse_minor("v1.30.4") == 30
    assert parse_minor("v1.20.15") == 20
    assert parse_minor(None) is None
    assert is_supported(20)
    assert not is_supported(19)
    assert support_level(20) == "compatible"
    assert support_level(23) == "supported"
    assert support_level(19) == "unsupported"


def test_kind_aliases() -> None:
    """模型常用简写应归一化为标准 Kind。"""
    assert normalize_kind("deploy") == "Deployment"
    assert normalize_kind("po") == "Pod"
    assert normalize_kind("svc") == "Service"


class _Resource:
    """模拟 Discovery 返回的 Resource，仅保留版本选择需要的字段。"""

    def __init__(self, group_version: str, preferred: bool = False):
        self.group_version = group_version
        self.preferred = preferred


def test_api_version_preference() -> None:
    """同一 Kind 多版本时，按兼容优先级选择（HPA/CronJob 示例）。"""
    resources = [
        _Resource("autoscaling/v1", preferred=True),
        _Resource("autoscaling/v2beta2"),
        _Resource("autoscaling/v2"),
    ]
    assert pick_resource(resources, "HorizontalPodAutoscaler").group_version == "autoscaling/v2"
    resources = [_Resource("batch/v1beta1"), _Resource("batch/v1")]
    assert pick_resource(resources, "CronJob").group_version == "batch/v1"


def test_redaction_removes_tokens_and_secret_values() -> None:
    """文本脱敏应移除 Bearer/密码，Secret 只保留键名。"""
    text = "Authorization: Bearer abcdefghijklmnopqrstuvwxyz\npassword=supersecret"
    redacted = redact_text(text)
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "supersecret" not in redacted
    secret = {
        "kind": "Secret",
        "metadata": {"name": "db", "namespace": "default"},
        "data": {"password": "c2VjcmV0"},
        "stringData": {"token": "abc"},
    }
    sanitized = sanitize_secret_resource(secret)
    assert sanitized["keys"] == ["password"]
    assert "data" not in sanitized
    assert "stringData" not in sanitized


def test_redact_obj_nested() -> None:
    """递归脱敏应处理嵌套字典中的敏感键。"""
    value = {
        "metadata": {"labels": {"app": "x"}},
        "token": "abc",
        "nested": {"password": "p"},
    }
    redacted = redact_obj(value)
    assert redacted["token"] == "***REDACTED***"
    assert redacted["nested"]["password"] == "***REDACTED***"
    assert redacted["metadata"]["labels"]["app"] == "x"


def test_policy_read_whitelist() -> None:
    """配置命名空间白名单后，未指定 namespace 或访问白名单外命名空间应被拒绝。"""
    policy = PolicyEngine(Settings())
    context = _context()
    decision = policy.check_tool_call(context, "k8s_list_resources", {"kind": "Pod"})
    assert not decision.allowed
    assert decision.code == "NAMESPACE_REQUIRED"
    decision = policy.check_tool_call(
        context, "k8s_list_resources", {"kind": "Pod", "namespace": "team-a"}
    )
    assert decision.allowed
    decision = policy.check_tool_call(
        context, "k8s_list_resources", {"kind": "Pod", "namespace": "team-b"}
    )
    assert not decision.allowed


def test_policy_write_guards() -> None:
    """写操作应受角色、只读、受保护命名空间和禁止资源类型约束。"""
    policy = PolicyEngine(Settings())
    context = _context()
    decision = policy.check_tool_call(
        context,
        "k8s_scale_workload",
        {"kind": "Deployment", "name": "x", "namespace": "team-a", "replicas": 3},
    )
    assert decision.allowed
    assert decision.risk_level == "L2"

    read_only = _context(read_only=True)
    decision = policy.check_tool_call(
        read_only,
        "k8s_scale_workload",
        {"kind": "Deployment", "name": "x", "namespace": "team-a", "replicas": 3},
    )
    assert not decision.allowed and decision.code == "READ_ONLY"

    viewer = _context(role="viewer")
    assert not policy.check_tool_call(
        viewer,
        "k8s_delete_resource",
        {"kind": "Pod", "name": "x", "namespace": "team-a"},
    ).allowed

    protected = policy.check_tool_call(
        context,
        "k8s_delete_resource",
        {"kind": "Pod", "name": "x", "namespace": "kube-system"},
    )
    assert not protected.allowed

    forbidden = policy.check_tool_call(
        context,
        "k8s_delete_resource",
        {"kind": "Namespace", "name": "team-a", "namespace": None},
    )
    assert not forbidden.allowed and forbidden.code == "FORBIDDEN_KIND"


def test_policy_manifest_limits() -> None:
    """非法 YAML 和 Secret 写入应被策略拒绝。"""
    policy = PolicyEngine(Settings())
    context = _context()
    invalid = policy.check_tool_call(
        context, "k8s_apply_manifest", {"manifest_yaml": "not: [valid"}
    )
    assert not invalid.allowed
    secret = policy.check_tool_call(
        context,
        "k8s_apply_manifest",
        {
            "manifest_yaml": "apiVersion: v1\nkind: Secret\nmetadata:\n  name: x\n  namespace: team-a\n"
        },
    )
    assert not secret.allowed and secret.risk_level == "L4"


def test_api_version_fallback_for_k8s_120() -> None:
    """1.20 集群上使用 autoscaling/v2 时，应回退到 Discovery 提供的 v2beta2。"""
    from app.k8s.ops import K8sOps

    class _Search:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        def search(self, kind: str, api_version: str | None = None):
            self.calls.append((kind, api_version))
            if api_version == "autoscaling/v2":
                return []
            return [_Resource("autoscaling/v2beta2")]

    class _Dynamic:
        def __init__(self) -> None:
            self.resources = _Search()

    class _Client:
        def __init__(self) -> None:
            self.dynamic = _Dynamic()

    client = _Client()
    ops = K8sOps(client)
    resource = ops.resolve_resource("hpa", "autoscaling/v2")
    assert resource.group_version == "autoscaling/v2beta2"
    assert client.dynamic.resources.calls == [
        ("HorizontalPodAutoscaler", "autoscaling/v2"),
        ("HorizontalPodAutoscaler", None),
    ]


def test_typed_kubernetes_objects_use_wire_camel_case() -> None:
    """强类型 K8s 模型应转换为 API wire format（camelCase）。"""
    from kubernetes.client import (
        V1Node,
        V1NodeCondition,
        V1NodeSpec,
        V1NodeStatus,
        V1NodeSystemInfo,
        V1ObjectMeta,
    )

    from app.k8s.ops import _obj_to_dict

    node = V1Node(
        metadata=V1ObjectMeta(name="n1"),
        spec=V1NodeSpec(unschedulable=True),
        status=V1NodeStatus(
            conditions=[V1NodeCondition(type="Ready", status="True")],
            node_info=V1NodeSystemInfo(
                kubelet_version="v1.30.4",
                architecture="amd64",
                boot_id="",
                container_runtime_version="",
                kernel_version="",
                kube_proxy_version="",
                machine_id="",
                operating_system="",
                os_image="",
                system_uuid="",
            ),
        ),
    )
    data = _obj_to_dict(node)
    assert data["status"]["nodeInfo"]["kubeletVersion"] == "v1.30.4"
    assert data["status"]["conditions"][0]["type"] == "Ready"


def test_settings_accepts_csv_and_json_lists(monkeypatch) -> None:
    """列表配置应同时支持逗号分隔和 JSON 数组，不能被 pydantic-settings 误当 JSON。"""
    monkeypatch.setenv("ALLOWED_ORIGINS", "http://a:1,http://b:2")
    monkeypatch.setenv("PROTECTED_NAMESPACES", "kube-system,custom-ns")
    settings = Settings()
    assert settings.allowed_origins == ["http://a:1", "http://b:2"]
    assert settings.protected_namespaces == ["kube-system", "custom-ns"]

    monkeypatch.setenv("ALLOWED_ORIGINS", '["http://x:1","http://y:2"]')
    settings = Settings()
    assert settings.allowed_origins == ["http://x:1", "http://y:2"]


def test_kubeconfig_cipher_roundtrip() -> None:
    """kubeconfig 加密后应能正确解密，且密文不等于明文。"""
    cipher = KubeconfigCipher(b"1" * 32)
    token = cipher.encrypt('{"apiVersion":"v1"}')
    assert cipher.decrypt(token) == '{"apiVersion":"v1"}'
    assert token != '{"apiVersion":"v1"}'
