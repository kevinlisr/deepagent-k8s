---
name: ingress-troubleshooting
description: 诊断 Ingress 5xx/404/502/503：IngressClass、规则、Backend Service、Endpoints、TLS 与控制器日志
---

# Ingress 异常诊断 SOP

## 步骤
1. `k8s_get_resource("Ingress", name, namespace)`：
   - 检查 ingressClassName、rules.host/path/pathType、backend service name/port、TLS。
2. `k8s_relationship("Ingress", name, namespace)`：
   - 获取后端 Service 和 Endpoints。
3. 检查 Service：
   - 端口 name/number 与 Ingress backend 端口一致。
   - 转 service-no-endpoints skill 排查无 Endpoint。
4. 检查 Ingress Controller：
   - 确认 controller Pod 正常运行（通常在 ingress-nginx 命名空间）。
   - 注意：MVP 只读；如无权限查看 controller，说明限制。
5. 检查 404 vs 502/503：
   - 404：host/path 规则不匹配、pathType 错误、IngressClass 未被控制器处理。
   - 502/503：后端无 Endpoint、端口错误、Pod 未 Ready、超时。
6. 检查 TLS：
   - Secret 是否存在、证书域名是否匹配；Secret 只看元数据。
7. 检查注解：
   - rewrite-target、proxy-body-size、timeout、ssl-redirect 等是否导致行为异常。

## 判定要点
- 所有 Ingress 都 404：IngressClass/控制器问题。
- 单个 host/path 404：规则或 pathType。
- 502/503：Service/Endpoints/端口/探针。
- 504：后端超时或 controller timeout 配置。

## 输出
HTTP 状态与含义、规则/Service/Endpoints 证据、根因与建议、涉及变更及风险。
