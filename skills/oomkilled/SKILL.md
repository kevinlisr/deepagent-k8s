---
name: oomkilled
description: 诊断 OOMKilled：容器内存限制、实际使用、节点内存压力、JVM/运行时堆配置与重启历史
---

# OOMKilled 诊断 SOP

## 步骤
1. `k8s_describe_resource("Pod", name, namespace)`：
   - 查看 `lastState.terminated.reason=OOMKilled`、exitCode=137、restartCount。
   - 查看 resources.requests/limits.memory。
2. `k8s_top("pods", namespace)`：
   - 对比实际使用量与 limit；注意 metrics 可能有延迟。
3. 检查容器启动参数与环境变量：
   - JVM `-Xmx`/`-XX:MaxRAMPercentage`、Node `--max-old-space-size`、Python 进程内存。
   - 是否存在缓存/批处理导致峰值。
4. 检查节点：
   - `k8s_describe_resource("Node", nodeName)` 查看 MemoryPressure。
   - 查看同节点其他 Pod 是否也 OOM。
5. 检查是否近期变更：
   - 镜像、资源配置、副本数、流量变化。
6. 区分容器 OOM 与节点 OOM：
   - 容器 reason=OOMKilled 且 limit 命中：容器级。
   - 节点 NotReady/MemoryPressure、Pod 被 Evicted：节点级。

## 判定要点
- 使用量接近 limit 后被杀：limit 过低或内存增长。
- 启动即 OOM：堆参数或基础镜像/启动脚本问题。
- 节点压力：需要迁移/扩容节点或调整 requests/limits。
- 多个副本同时 OOM：应用内存模型或流量突增。

## 输出
OOM 证据、limit/实际使用、可能原因、建议动作（提高 limit、调整堆参数、优化内存、扩容节点、回滚），并给出风险。
