# Family Model Gateway

独立的本地模型网关，通过 OpenAI Responses API 接入 DeepTutor。默认模型为 `gpt-6.2-sol`，并发上限为 2。Felix、Jayden 使用 DeepTutor 自己的账号和数据目录，模型调用由本机网关统一处理。

网关运行时代码没有 DeepTutor 导入依赖。DeepTutor 侧使用 `Custom` 提供商、`openai_responses` API 格式和原生用户模型授权。项目使用自己的 Python 虚拟环境。

## 本机部署

| 项目 | 路径或地址 |
| --- | --- |
| 项目 | `E:\K12\DeepTutor\model-gateway` |
| 私有运行数据 | `E:\K12\DeepTutor\data\system\model-gateway` |
| 模型接口 | `http://127.0.0.1:8791/v1` |
| 健康检查 | `http://127.0.0.1:8791/healthz` |
| DeepTutor | `http://localhost:3782` |
| DeepTutor 中的名称 | `Family Codex Gateway` |

运行数据包含网关访问密钥、独立 OAuth 凭据、模型元数据、配置备份和验证报告。备份整个私有目录时应按凭据文件保管。日志记录请求编号、模型和执行状态。

## Python 环境与依赖

网关使用 `model-gateway\.venv`，由本机 `py312` 的 Python 3.12 创建。DeepTutor 当前使用 `py314`，两者分别安装依赖。这样升级网关的 FastAPI、httpx 等库时，不会直接改变 DeepTutor 环境中的包版本，便于分别验证和回滚。启动脚本明确调用 `.venv\Scripts\python.exe`，无需手动激活环境。

独立虚拟环境不要求固定使用 Python 3.12。当前已验证的是 3.12，使用 3.14 创建独立环境需要重新安装并检查依赖和接口。Windows 虚拟环境仍依赖创建它的基础 Python，卸载或迁移 `py312` 前应重建网关环境。

新部署时，在项目目录使用目标 Python 创建环境，再安装已锁定的依赖。下面的命令适用于已安装 Python 3.12 且可使用 Windows Python 启动器的机器：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m family_gateway.cli --state ..\data\system\model-gateway init
```

随后完成下文的登录、启动与接入步骤。仓库只保存代码、文档及依赖清单，`data/`、`.venv/`、日志和缓存均不纳入版本控制。新机器需要重新授权，或通过单独受保护的备份恢复私有运行数据。

## 日常启动和登录

在项目目录运行下列 PowerShell 命令。

```powershell
.\start.ps1
.\stop.ps1
```

`install-autostart.ps1` 注册当前 Windows 用户登录后的自动启动任务。任务名为 `DeepTutor Family Model Gateway`。服务监听回环地址，并校验网关访问密钥。

需要重新授权时运行下列命令，然后在浏览器打开命令输出的 URL 并登录订阅账号。回调监听 `localhost:1457`。

```powershell
.\.venv\Scripts\python.exe -m family_gateway.cli --state ..\data\system\model-gateway login
```

网关使用独立 OAuth 登录，拥有自己的刷新令牌。刷新在单工作进程内串行执行，凭据通过原子文件替换保存。首次部署已核对网关与原 DeepTutor 登录属于同一个订阅账号。

## 接入与回滚

接入脚本通过 DeepTutor 的设置接口添加网关模型、选择默认模型，并为 Felix 授权。Jayden 当前拥有管理员角色。脚本会备份原模型配置及授权，运行时不会修改学习资料。维护脚本需要部署管理员文件的本机访问权限，短期认证令牌只保存在内存中。

```powershell
.\.venv\Scripts\python.exe scripts\connect_deeptutor.py --data ..\data --state ..\data\system\model-gateway
```

恢复接入前的默认模型并移除网关授权时运行以下命令。脚本保留后续添加的其他提供商配置。初始备份由私有目录中的 `installation.json` 指定。

```powershell
.\.venv\Scripts\python.exe scripts\rollback_deeptutor.py --state ..\data\system\model-gateway
```

## 升级验证

DeepTutor 和网关分别升级。DeepTutor 升级后，检查提供商中的 Base URL、Responses 格式、默认模型及 Felix 授权，再执行以下检查。账号验证会创建明确标注用途的测试聊天，并检查两边互相读取会话均被拒绝。

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\verify_gateway.py --state ..\data\system\model-gateway
.\.venv\Scripts\python.exe scripts\verify_deeptutor.py --data ..\data --state ..\data\system\model-gateway
```

`verify_deeptutor.py --models-only`（保留上面的 `--data` 和 `--state` 参数）只检查两个账户的模型选项，不发送模型请求。升级后也应使用 Felix 账户打开聊天页，确认模型及推理强度菜单正常显示。

DeepTutor 1.7.3 的普通用户模型接口会把缺失的推理强度列表返回为 `null`，前端读取时会出现 `Cannot read properties of null (reading 'map')`。接入脚本会从订阅模型目录读取 `supported_reasoning_levels`，写入现有配置字段 `codex_supported_reasoning_levels`，避免此错误。此兼容处理集中在本网关的接入脚本，无需修改 DeepTutor 源码。重新接入时会继续保留这一配置。

`requirements.lock` 记录本次验证的依赖版本。迁移到其他电脑后，可以用 Python 3.12 创建 `.venv`，安装该文件，再用 `pip install -e .` 安装本项目。运行数据目录可通过 `--state` 单独指定。

## 接口和边界

提供 `/v1/models` 和 `/v1/responses`。Responses 同时支持流式输出、完整结果、函数工具调用及完整历史重放。DeepTutor 应明确选择 Responses 格式。当前没有实现 Chat Completions 接口。

网关强制 `store=false`，每次请求使用独立路由编号，要求调用方传入完整历史。聊天记录、记忆、教材权限、阅读进度和学习状态由 DeepTutor 按账号管理。网关没有读写这些学习数据的代码。

Codex 的请求格式会忽略温度和最大输出 token 参数。输入中继承的这些参数由网关移除，输出预算由上游模型决定。上游失败和额度限制会返回调用方，已经开始输出的请求不会自动重新提交。

模型目录使用订阅账号的实时结果。网关每天最多查询一次官方 npm 注册表中的 Codex 稳定版本号，用于目录协议兼容，失败时使用已缓存的版本号。Codex 登录和请求协议今后发生变化时，维护范围主要集中在网关的 `auth.py` 和 `app.py`。

个人订阅的使用仍受 OpenAI 账号规则和额度限制约束。共享部署时的订阅使用安排由账号所有者负责确认。
