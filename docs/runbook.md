# AMS 运行手册

## 身份与权限

生产环境使用 HTTPS JWKS、RS256 以及显式的 `AMS_AUTH_ISSUER` 和 `AMS_AUTH_AUDIENCE`。令牌必需声明为 `tenant_id`、`sub`、`azp`、`agent_id`、`iat` 和 `exp`。授权身份系统应在验证调用服务及最终用户委托之后签发令牌。`scope` 是由空格分开的操作权限。

`scope_grants` 保存项目和团队当前成员资格。共享会话的创建需要 `read` 和 `share_events`。共享记忆的管理按操作需要 `write`、`feedback`、`delete`、`dream`、`dream_publish` 或 `export`，均同时要求 `read`。变更权限使用单独的管理角色，提交后应用读取当前数据库权限。服务进程和 Worker 使用非表拥有者、无 RLS 绕过权限的角色，并在事务内设置租户和主体。

`trusted_services` 为各租户登记能认证最终用户确认和可信工具执行的 Runtime。用户确认事件应来自认证后的原话。项目决策还需写入权限和共享证据。测试规则的工具证明需在同一会话、工具、提交版本和环境中给出配对对照，包含相同的 `comparison` 和 `comparison_result`。对于 `required`，有条件时通过且无条件时失败。对于 `not_required`，两次均通过。确认事件及工具证明由 Runtime 根据外部可信来源提交。

文档证据引用 `document_sources` 中已登记的文档引用、版本和范围。源系统的 ACL 同步需要在授权变化或文档撤回时更新该表。证据登记和读取会重新检查当前登记状态。

## 探针与指标

`GET /healthz` 检查进程。`GET /readyz` 检查已迁移的 PostgreSQL 与运行角色。`GET /metrics` 提供 Prometheus 请求量、延迟直方图和上下文估算用量。可将 `deploy/grafana-dashboard.json` 导入 Grafana 并选择 Prometheus 数据源。部署时限制探针和指标的访问，并在网关限制请求速率及正文大小。

定位异常上下文时，用 `X-Request-ID` 或 `snapshot_id` 查 `audit_log`。通过 `GET /v1/memories/{id}/revisions/{revision}` 核对该修订证据，需要 `memory:audit`。证据无法访问或过期时，诊断输出会提供不可用证据数。具有 `event:read` 时，可用 `GET /v1/sessions/{id}/events` 按序号浏览当前可访问的脱敏摘录。改正已保存的事实时，提交 `expected_revision` 和新证据。收到 `REVISION_CONFLICT` 时，重新读取当前修订并让调用方决定应采用哪份证据。

## 归档与删除

大事件的脱敏正文与 Outbox 在同一事务写入。Worker 使用固定对象键重试上传，校验内容摘要后才完成归档。文件归档由 `AMS_ARCHIVE_DIR` 配置。S3 兼容归档通过 `AMS_OBJECT_STORAGE_BUCKET`、可选的 `AMS_OBJECT_STORAGE_ENDPOINT` 和部署环境提供的凭据启用。生产 Bucket 使用私有访问和独立加密配置。

需要监控 Outbox 中未完成任务数量、持续时间与重试次数。暂停 Worker 时，线上查询依然根据当前权限、事务删除状态和保留期过滤。删除事务登记墓碑及历史来源，并排队清理正文、证据链、历史修订内容、待发布差异、向量和导出依赖。删除发起者可查询清理进度。发现终态清理失败时，在确认失败原因已解决后，由管理角色在同一事务恢复该清理作业和原 Outbox 记录的等待状态。

备份上线前，按组织策略规划 PostgreSQL 与对象存储的加密、恢复和保留期。将长期删除台账独立保存在受访问控制的存储中。恢复演练先隔离 API 和 Worker，在恢复环境重放晚于备份的删除记录，清除相关行、作业和衍生索引，再验证当前 ACL 与历史删除结果后开放流量。

## Dreaming、Wiki 与发布门槛

Dreaming 由数据库 Outbox 分发到按租户配置的 Worker。作业记录读取基线，发布时重新检查 Scope 版本、作业持有者权限、现行证据和墓碑。回滚追加修订。若被影响的条目之后有其他改动，回滚会整体拒绝。启用模型 Embedding 之前，确认端点的数据策略与保留期符合部署要求，使用新模型版本时重建向量。

试点需要用目标 Agent 的任务和负载独立测量检索召回、任务成功变化、P95、目标 tokenizer 成本和安全隔离。生产上线前执行备份恢复与删除演练。TLS、KMS、企业身份接入、保留分区和跨实例监控由部署环境提供。

使用 `ams-evals cases.json` 回放已标注的检索请求。每个案例包含 `name`、与搜索接口相同的 `request`、`expected_ids`，以及可选的 `forbidden_ids` 和 `expected_status`。通过 `AMS_EVAL_TOKEN` 指定案例对应的授权身份。工具报告按请求 limit 计算的平均召回率和精确率，以及成功查询的 P95。按用户身份分别运行撤权、纠错、删除和无匹配案例。
