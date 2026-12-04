---
name: pending-pod
description: 诊断 Pod Pending：调度失败、资源不足、节点选择器/亲和性、污点与容忍、PVC 未绑定
---

# Pod Pending 诊断 SOP

## 步骤
1. `k8s_describe_resource("Pod", name, namespace)`：
   - 查看 `status.phase=Pending`、Conditions（尤其是 `PodScheduled=False`）。
2. `k8s_get_events(namespace, kind="Pod", name, since_minutes=60)`：
   - 关注 `FailedScheduling` 的 message，例如 `Insufficient cpu`、`node(s) had untolerated taint`、`didn't match node selector`、`volume node affinity conflict`。
3. 检查调度约束：
   - nodeSelector、affinity、topologySpreadConstraints、tolerations。
   - `k8s_describe_resource("Node", ...)` 查看节点可分配资源和污点。
4. 检查存储：
   - 如果 Pod 引用 PVC，`k8s_describe_resource("PersistentVolumeClaim", pvcName, namespace)` 查看是否 Pending。
   - 转 pvc-pending skill。
5. 检查 ResourceQuota：
   - `k8s_capacity_check(namespace)`。
6. 检查是否所有节点 NotReady 或 cordon：
   - `k8s_list_resources("Node")` 和 `k8s_cluster_info()`。

## 判定要点
- `Insufficient cpu/memory`：资源请求过高或节点无空间。
- `untolerated taint`：缺少 toleration 或节点被 cordon/drain。
- `node(s) didn't match Pod's node affinity/selector`：标签或亲和性配置错误。
- `pod has unbound immediate PersistentVolumeClaims`：存储问题。
- `exceeded quota`：配额不足。

## 输出
Pending 原因分类、证据事件、涉及节点/PVC/配额、建议动作（调整 requests、节点、污点容忍、PVC、配额），并说明是否需要变更审批。
