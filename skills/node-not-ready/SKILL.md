---
name: node-not-ready
description: 诊断 Node NotReady：节点 Conditions、kubelet/容器运行时、资源压力、网络、污点与受影响 Pod
---

# Node NotReady 诊断 SOP

## 步骤
1. `k8s_describe_resource("Node", name)`：
   - 查看 Conditions：Ready、MemoryPressure、DiskPressure、PIDPressure、NetworkUnavailable。
   - 查看 `nodeInfo`（kubeletVersion、containerRuntimeVersion、osImage）。
   - 查看 taints、unschedulable。
2. `k8s_get_events(namespace="default", since_minutes=120)` 或按节点对象过滤：
   - 关注 `NodeNotReady`、`Rebooted`、`Starting`、`NodeHasDiskPressure`、`EvictionThresholdMet`。
3. `k8s_list_resources("Pod", namespace=None, field_selector="spec.nodeName=<name>")`：
   - 统计该节点上的 Pod、异常 Pod、DaemonSet。
4. `k8s_top("nodes")`：
   - 查看 CPU/内存使用；若 metrics 不可用，说明限制。
5. 检查节点是否被 cordon/drain：
   - spec.unschedulable、taints。
6. 常见原因分类：
   - kubelet 停止/证书过期/配置错误。
   - 容器运行时异常。
   - 磁盘/内存/PID 压力。
   - 网络插件异常。
   - 云主机宕机/维护。
7. MVP 只读：不要尝试重启 kubelet 或修改节点；建议联系平台/云厂商并给出证据。

## 判定要点
- Ready=False + kubelet 停止：节点级故障。
- DiskPressure/MemoryPressure：需要清理或扩容。
- NetworkUnavailable：CNI/网络插件。
- 单节点异常且 Pod 可迁移：评估 drain（P1，需要审批）。

## 输出
节点状态、Conditions、受影响 Pod 数量与关键工作负载、可能原因、建议动作（迁移、扩容、修复 kubelet/CNI、联系平台），并标注风险和需人工确认项。
