# Agent Memory Service

AMS 是供 Agent Runtime 调用的长期记忆服务。PostgreSQL 保存会话事件、记忆修订、证据和授权范围。FastAPI 提供注册会话、写入、检索、上下文构建、纠错、删除和自动记忆设置。Python SDK 和三个 Agent 工具位于 `ams.sdk`。

## 本地启动

需要 Python 3.12 或更新版本，以及 PostgreSQL 16。以下 PowerShell 示例使用 Docker Compose。数据库和归档保存在命名卷中，自带演示身份仅适合本地开发。

```powershell
function New-AmsSecret { python -c 'import secrets; print(secrets.token_hex(32))' }
$env:AMS_DB_ADMIN_PASSWORD = New-AmsSecret
$env:AMS_RUNTIME_PASSWORD = New-AmsSecret
$env:AMS_AUTH_DEV_SECRET = New-AmsSecret
$env:AMS_DIGEST_KEY = New-AmsSecret
$env:AMS_MIGRATION_DATABASE_URL = "postgresql://postgres:${env:AMS_DB_ADMIN_PASSWORD}@db/ams"
$env:AMS_DATABASE_URL = "postgresql://ams_runtime:${env:AMS_RUNTIME_PASSWORD}@db/ams"
docker compose -f deploy/docker-compose.yml up -d --build
Get-Content deploy/demo-seed.sql -Raw | docker compose -f deploy/docker-compose.yml exec -T db psql -U postgres -d ams -v ON_ERROR_STOP=1
docker compose -f deploy/docker-compose.yml exec -T -e AMS_DEMO_API_URL=http://127.0.0.1:8000/v1 api python -m ams.demo
```

OpenAPI 交互文档位于本机 `http://127.0.0.1:8080/docs`。演示程序以真实 HTTP 请求提交一条用户确认，在新的会话中召回并裁剪上下文。直接使用 PostgreSQL 时，设置 `AMS_MIGRATION_DATABASE_URL`、`AMS_RUNTIME_PASSWORD`、`AMS_DATABASE_URL` 和鉴权变量后运行下列命令。

```text
python -m pip install -e ".[test]"
ams-migrate
ams-api
ams-worker --tenant demo
```

## 接入 Runtime

1. Runtime 取得身份系统签发的委托令牌，经 SDK 注册会话。
2. 调用 `memory_reference` 获取历史背景，并提供实际模型的 tokenizer 和渲染包装。模型不可用计数或 AMS 暂不可用时，SDK 返回空背景。
3. 使用 `append` 批量提交事件。普通历史消息和工具输出可供审阅。激活记忆依赖具有当前访问权限、能支持该修订的结构化证据。
4. 将 `MemoryTools` 的三个方法注册为工具。Runtime 在构造时提供范围。用户主动保存、纠错和删除走各自的权限接口。
5. 确认尾部事件提交成功后关闭会话。重试同一修改操作时复用原有幂等键。

## LangGraph ReAct 记忆测试

该示例使用 LangGraph 调度模型和 AMS 检索工具。每轮先召回与用户输入相关的历史记忆，模型也可以调用 `memory_search` 和 `memory_get`；`--trace` 显示召回结果和工具调用。模型需要支持标准 OpenAI Chat Completions 工具调用接口。

先按“本地启动”启动服务并执行 `demo-seed.sql`，在设置了同一个 `AMS_AUTH_DEV_SECRET` 的 PowerShell 中运行：

```powershell
python -m pip install -e ".[test,react]"
$env:OPENAI_MODEL = "你的模型名称"
$env:OPENAI_API_KEY = "你的模型 API Key"
# 使用 OpenAI 兼容服务时设置；使用默认 OpenAI 接口时无需设置。
$env:OPENAI_BASE_URL = "https://你的模型服务地址/v1"
python -m ams.react_agent --trace
```

AMS 地址默认为 `http://127.0.0.1:8080/v1`，可通过 `AMS_DEMO_API_URL` 修改。本地 demo 令牌仅供测试，有效期为一小时；过期后重新启动程序。也可以设置 `AMS_AGENT_TOKEN` 和与令牌 `sub` 一致的 `AMS_AGENT_USER_ID` 使用已有身份；该令牌需要 `session:create`、`session:close`、`event:write`、`context:read`、`memory:read`、`memory:write` 和 `memory:explicit` 权限，服务身份还需具备认证用户确认事件的权限。

启动后可以输入：

```text
/remember 解释集成测试时请使用中文并给出命令和预期结果
/new
我的集成测试偏好是什么？
/quit
```

`/remember` 只保存明确提供的用户偏好，并显示 AMS 返回的记忆 ID 和状态；只有 `active` 记忆可自动召回，`candidate` 需要经过服务端校验。`/new` 开始新会话并清空进程中的短期对话；保存的长期记忆由 AMS 管理。检索使用现有关键词匹配，因此测试问题应包含相关关键词。如果事件提交未得到确认，程序会报告错误并保留会话，不会将其关闭。

示例用 UTF-8 字节数限制记忆上下文，适合测试，但不能保证不同模型的准确 token 预算。生产接入应使用目标模型的 tokenizer 并计入实际消息包装。

## 功能开关

| 开关 | 启用效果 |
| --- | --- |
| `AMS_DREAMING_ENABLED` | 会话结束后的已核验证据整理，支持差异审阅、版本校验发布和逆向修订回滚 |
| `AMS_VECTOR_SEARCH_ENABLED` | 启用混合检索，需配置 `AMS_EMBEDDING_URL` 和带版本的 `AMS_EMBEDDING_MODEL` |
| `AMS_WIKI_ENABLED` | 启用按标签生成的主题 Wiki、可选导航注入和异步导出 |

全部开关默认关闭。Dreaming 使用可信事件中的显式证据进行规则核验。同一版本和环境下观测到的冲突可以进入审阅，模型提取与语义归并可后续扩展。向量排序使用 PostgreSQL 的精确余弦计算，适用于试点规模。Wiki 在读请求中根据当前修订生成。导出作业保存修订及证据清单，并在下载时重新检查。

## 验证

运行 `python -m pytest -q`；安装 `react` 可选依赖后，LangGraph 测试使用模拟模型和 HTTP 服务，不需要模型凭据。在可丢弃的 PostgreSQL 16 数据库中先运行迁移并配置运行角色，然后设置 `AMS_TEST_MIGRATION_URL` 和 `AMS_TEST_DATABASE_URL` 运行完整集成测试。集成测试按用例创建独立租户；未设置两个测试 DSN 时跳过数据库测试。

部署、认证、归档和清理说明见 [运行手册](docs/runbook.md)。原始接口与分阶段验收条件见 [技术设计](docs/technical_design.md)。
