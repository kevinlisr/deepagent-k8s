---
name: pvc-pending
description: 诊断 PVC Pending：StorageClass、Provisioner、容量、AccessMode、节点亲和与事件
---

# PVC Pending 诊断 SOP

## 步骤
1. `k8s_describe_resource("PersistentVolumeClaim", name, namespace)`：
   - 查看 status.phase、storageClassName、accessModes、resources.requests.storage、volumeName。
2. `k8s_get_events(namespace, kind="PersistentVolumeClaim", name, since_minutes=60)`：
   - 关注 `ProvisioningFailed`、`FailedBinding`、`no persistent volumes available`、`waiting for first consumer`。
3. 检查 StorageClass：
   - `k8s_get_resource("StorageClass", storageClassName)`：provisioner、volumeBindingMode、parameters、allowVolumeExpansion。
   - 不存在或 provisioner 不可用会导致无法动态供给。
4. 检查容量与 AccessMode：
   - 请求容量是否超过后端可用容量。
   - RWO/RWX/ROX 是否被后端支持。
5. 检查节点亲和：
   - `WaitForFirstConsumer` 需要 Pod 调度后才绑定；确认 Pod 是否 Pending 在存储约束上。
6. 检查 PV：
   - `k8s_list_resources("PersistentVolume")` 是否存在可匹配的静态 PV（容量、accessModes、storageClassName、claimRef）。
7. 检查配额与限制：
   - ResourceQuota 中 requests.storage 是否耗尽。

## 判定要点
- `storageClassName` 为空且无默认 StorageClass：无法动态供给。
- Provisioner Pod 异常/权限不足：ProvisioningFailed。
- WaitForFirstConsumer + Pod 无法调度：先解决 Pod 调度。
- 容量/AccessMode 不匹配：静态 PV 无法绑定。

## 输出
PVC 状态、StorageClass/Provisioner 证据、失败原因、建议动作（创建/修正 StorageClass、调整容量/AccessMode、修复 provisioner、调度 Pod），并说明数据风险。
