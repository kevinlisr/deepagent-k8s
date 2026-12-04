---
name: service-no-endpoints
description: 诊断 Service 无 Endpoint/访问不通：Selector、Pod Ready、Port/TargetPort、Endpoints 与 NetworkPolicy
---

# Service 无 Endpoint 诊断 SOP

## 步骤
1. `k8s_get_resource("Service", name, namespace)`：
   - 记录 spec.selector、ports（port/targetPort/protocol/name）、type、clusterIP。
2. `k8s_get_resource("Endpoints", name, namespace)`（或 `k8s_relationship("Service", ...)`）：
   - 若 subsets 为空，说明没有匹配且 Ready 的 Pod。
3. `k8s_list_resources("Pod", namespace, label_selector=...)`：
   - 用 Service selector 查 Pod，确认标签完全匹配。
   - 检查 Pod Ready 状态；未 Ready 的 Pod 不会进入 Endpoints（除非 publishNotReadyAddresses）。
4. 检查 targetPort：
   - 必须是容器实际监听端口或命名端口；确认 containerPort/name 一致。
5. 检查 Pod 是否处于 Running/Ready：
   - 如果 Pod 本身异常，先按对应故障 SOP 诊断。
6. 检查 NetworkPolicy（P1 能力，MVP 可提示）：
   - 是否存在隔离入站流量的策略。
7. Ingress 场景：
   - `k8s_relationship("Ingress", ...)` 确认 backend service 名称/端口正确。

## 判定要点
- Selector 不匹配：标签拼写、额外标签、Deployment 模板改了但 Service 没改。
- Pod 未 Ready：探针失败、启动未完成、资源不足。
- targetPort 错误：Service 有 Endpoint 但连接被拒绝/超时。
- 多端口 Service：端口 name 必须与 Ingress/调用方一致。
- NetworkPolicy：有 Endpoint 但流量被隔离。

## 输出
断点位置（Selector/Ready/Port/Endpoints/NetworkPolicy）、证据、修复建议（改 selector、端口、探针、策略），并说明影响范围。
