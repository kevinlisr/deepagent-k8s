---
name: imagepullbackoff
description: 诊断 ImagePullBackOff/ErrImagePull：镜像地址、tag、私有仓库凭证、网络与节点拉取问题
---

# ImagePullBackOff 诊断 SOP

## 步骤
1. `k8s_describe_resource("Pod", name, namespace)`：
   - 查看 `containerStatuses[].state.waiting.reason` 和 message。
   - 记录完整 image 字符串、imagePullPolicy。
2. `k8s_get_events(namespace, kind="Pod", name, since_minutes=60)`：
   - 关注 `Failed`、`FailedToRetrieveImagePullSecret`、`ErrImagePull`、`ImagePullBackOff`。
3. 检查 Pod spec 的 `imagePullSecrets` 是否存在；Secret 只查元数据，不读取值。
4. 检查镜像地址：
   - 是否缺少 registry 前缀、tag 拼写错误、tag 不存在。
   - 是否使用了禁止的 latest 或私有 registry。
5. 节点侧因素：
   - `k8s_relationship("Pod", ...)` 查看 pod 所在节点。
   - `k8s_describe_resource("Node", nodeName)` 查看节点状态和污点。
   - 判断是否为节点网络/registry 访问问题（结合事件 message）。
6. 如果是新建或刚更新的 Deployment，检查是否为本次发布引入的镜像错误。

## 判定要点
- `manifest unknown` / `not found`：tag 或镜像名错误。
- `unauthorized` / `authentication required`：imagePullSecret 缺失或凭证过期。
- `dial tcp ... timeout` / `connection refused`：节点到 registry 网络问题。
- `toomanyrequests`：仓库限流。
- 事件中同时出现多个节点：更可能是镜像本身或凭证问题。

## 输出
失败的镜像、失败原因、受影响 Pod、证据事件、建议动作（修正镜像、补充 pull secret、检查网络/限流），以及是否需要回滚。
