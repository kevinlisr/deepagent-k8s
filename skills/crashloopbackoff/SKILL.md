---
name: crashloopbackoff
description: 诊断 Pod CrashLoopBackOff：结合容器状态、上一轮日志、事件、探针和资源配置定位反复崩溃原因
---

# CrashLoopBackOff 诊断 SOP

## 目标
找出容器反复退出的直接原因，并区分应用错误、配置错误、探针问题和资源问题。

## 步骤
1. `k8s_describe_resource(kind="Pod", name=..., namespace=...)`：
   - 查看 `containerStatuses` 的 `state.waiting.reason`、`lastState.terminated.reason/exitCode`。
   - 查看 `restartCount`、`ready`、Conditions。
2. `k8s_get_events(namespace, kind="Pod", name, since_minutes=60)`：
   - 关注 `BackOff`、`Unhealthy`、`FailedMount`、`Failed`、`OOMKilling`。
3. `k8s_get_logs(pod, namespace, container=..., previous=True, tail_lines=300)`：
   - 读取上一轮崩溃日志，优先看最后 100 行和异常堆栈。
   - 若容器从未启动，检查镜像/命令错误。
4. `k8s_get_resource("Pod", name, namespace)`：
   - 检查 command/args、env、envFrom、volumeMounts、resources、livenessProbe/readinessProbe/startupProbe。
   - 检查引用的 ConfigMap/Secret 是否存在（Secret 只看元数据）。
5. 必要时 `k8s_relationship("Pod", name, namespace)` 确认上层 Deployment/RS 和 Service。
6. 如怀疑资源不足，`k8s_capacity_check(namespace)` 并查看节点可分配资源。

## 判定要点
- OOMKilled / exitCode 137：内存限制过低或内存泄漏。
- exitCode 1/2 + 应用堆栈：应用启动失败、配置错误、依赖不可用。
- `CreateContainerConfigError`：ConfigMap/Secret/ServiceAccount 缺失或键名错误。
- `CrashLoopBackOff` + 探针失败：启动慢、端口错误、健康检查路径错误。
- `ImagePullBackOff`：转 imagepullbackoff skill。
- `FailedMount`：存储/PVC/Secret/ConfigMap 挂载问题。

## 输出
现象、证据（事件/日志摘录/状态字段）、根因与置信度、建议动作（修改 resources、探针、配置、回滚等）、风险提示。
不要自动修改；修复动作交给变更流程审批。
