# MaxKB Skills

这里维护两个可单独安装的技能。按需安装其中一个，也可以同时启用。两个技能均使用 Python 标准库，无需运行 MCP 服务。

| 技能 | 适合的任务 | 运行环境 |
| --- | --- | --- |
| [maxkb-agents](skills/maxkb-agents/SKILL.md) | 自动识别 v2 和 v3，列出已发布的智能体，按名称对话，或让宿主选出合适的智能体 | Python 3.7+，MaxKB 管理 API 和匿名对话接口 |
| [maxkb-knowledge-maintenance](skills/maxkb-knowledge-maintenance/SKILL.md) | 自动识别 v2 和 v3，导入文档、维护知识库与段落、重试向量任务、验证检索。v3 支持独立图片 | Python 3.10+，支持 User Key 的 MaxKB 管理端 |

## 安装

在仓库根目录使用 Python 3.10 或更高版本运行打包脚本。

```bash
python3 scripts/package_skills.py
```

生成的 `dist/maxkb-agents.zip` 和 `dist/maxkb-knowledge-maintenance.zip` 均可直接上传到 WorkBuddy。
只需要一个安装包时，可执行 `python3 scripts/package_skills.py maxkb-knowledge-maintenance`。可用 `--output-dir` 指定输出位置。

在 WorkBuddy 中打开「专家·技能·连接器」→「技能」→「添加技能」→「上传技能」，选择对应 ZIP，并在「已安装」中启用。
每个技能在自己的安装目录中读取配置。详见 [WorkBuddy 安装、配置和使用](docs/workbuddy.md)。

其他支持本地 Skill 的宿主可直接复制 `skills/` 下的完整技能目录到宿主的技能目录。只复制要用的技能，保留文件夹名称。分享时使用打包脚本，避免带出本机配置。

## 从旧版迁移

原来的 `maxkb_agents` 已整理为 `skills/maxkb-agents/`。手动指定技能时使用新名称 `maxkb-agents`。
仓库根目录用于开发和打包，安装时选上表中的技能目录。已安装旧版的用户可先备份配置，装好新版后停用旧版，以免重复触发。

- 旧的 `python3 scripts/main.py`、`python3 scripts/main.py "问题" "智能体名称"` 仍然使用仓库根目录的 `.env`。
- 原有 Python 调用 `from scripts.main import list_agents, chat_to_agent` 保留，返回 JSON 字符串。
- 独立安装的智能体技能在自己的 `.env` 中沿用原配置项。知识库维护使用独立的 User Key。两个技能均不回退读取仓库根目录的凭据。
- 在每个入口中，进程环境变量优先于配置文件。原有 `.env` 无须删除。若两个技能要使用不同的工作空间，请分别在本地文件里填写，避免设置全局 `MAXKB_WORKSPACE_ID`。

## 本地运行

在相应的技能目录中将 `.env.example` 复制为 `.env`，用本机的纯文本编辑器填写。已有配置时请保留原文件。
每行写一组 `KEY=value`，支持成对的单引号或双引号，不展开变量，不在行尾添加注释。

### 自动识别 MaxKB 版本

两个技能默认使用 `MAXKB_VERSION=auto`，旧配置无需改动。每次调用先向管理端发送一次不带凭据的 `GET /profile`。无法识别时停止，不会改用另一版本重试。

已确认服务端版本时可在相应技能的 `.env` 中设置 `MAXKB_VERSION=v2` 或 `MAXKB_VERSION=v3` 跳过探测。版本选择的优先级依次为 `--maxkb-version`、进程环境变量、本地配置文件、默认值。若两个技能连接不同实例，避免全局指定版本。

两个入口均可单独运行 `version`，结果中的 `data.version` 为所选主版本，`data.source` 为 `profile`（自动识别）或 `override`（手动指定）。使用 `--maxkb-version auto version` 可忽略固定配置重新探测。

### 智能体对话

[智能体配置模板](skills/maxkb-agents/.env.example) 中，`MAXKB_DOMAIN` 填域名及协议，`MAXKB_WORKSPACE_ID` 默认是 `default`。
填写 `MAXKB_TOKEN`，或使用服务端支持的用户名密码登录。若 `MAXKB_USERNAME` 和 `MAXKB_PASSWORD` 均有值，优先登录获取令牌。
`MAXKB_API_PREFIX` 只影响管理路径。默认值 `/admin` 对应 `/admin/api`，留空对应 `/api`，填写 `/team/mk` 对应 `/team/mk/api`。
v2 使用 `/chat/api` 并发送文本消息。v3 使用 `/chat/api/v3` 下带智能体 ID 的会话接口，问题文本放在 `message.content`。两种版本都用同一条命令。

```bash
cd skills/maxkb-agents
python3 scripts/main.py version
python3 scripts/main.py
python3 scripts/main.py --limit 3
python3 scripts/main.py -- "如何修改发票抬头？" "客服助手"
```

无参数时返回包含 `name`、`desc` 的已发布智能体列表。用 `--limit N` 直接返回已发布智能体总数 `total` 和前 N 个名称 `names`，仅统计时用 `--limit 0`。同名智能体分别计数。

指定问题和名称时，脚本精确匹配唯一的已发布智能体，取得访问凭据并新建一次匿名会话，返回 `agent_name` 和 `answer`。无匹配或重名时不会发送问题。智能体必须允许匿名对话。
如需临时固定版本，可执行 `python3 scripts/main.py --maxkb-version v3 --limit 3`。旧入口的 `list_agents` 和 `chat_to_agent` 也支持可选的关键字参数 `maxkb_version`。

### 知识库维护

[知识库配置模板](skills/maxkb-knowledge-maintenance/.env.example) 使用完整管理 API 地址 `MAXKB_API_BASE` 和 `user-` 开头的 `MAXKB_USER_API_KEY`。
填写 `MAXKB_WORKSPACE_ID` 及可选的默认库 `MAXKB_KNOWLEDGE_ID` 后，可从仓库根目录进入该技能执行下面的命令。

```bash
cd skills/maxkb-knowledge-maintenance
python3 scripts/maxkb_knowledge.py version
python3 scripts/maxkb_knowledge.py knowledge list
python3 scripts/maxkb_knowledge.py knowledge get
python3 scripts/maxkb_knowledge.py document list --name "手册.pdf"
```

指定其他库时，将 `--knowledge-id ID` 放在资源名之前。可加 `--dry-run` 检查计划，不联网、不需要密钥。
两个版本均可用 `document import --file "手册.pdf"` 导入本地文档。v2 先分段再批量创建，v3 上传后按文件 ID 导入。
v3 仍支持 `document import --input import.json` 和 `image import --file-id FILE_ID`。v2 不支持独立图片、以图搜图以及直接用临时文件 ID 导入文档。
详细命令、数据格式和处理状态见[管理 API 参考](skills/maxkb-knowledge-maintenance/references/api.md)。

## 维护和测试

`skills/` 保存可独立运行的源码，`tests/` 保存离线测试，`scripts/package_skills.py` 按文件清单生成 ZIP。
添加运行时依赖文件时同步更新打包清单和解压测试。凭据、测试、缓存和本地安装元数据均不打包。

```bash
python3 -m unittest discover -s tests
```

测试使用模拟响应和临时目录，不需要 MaxKB 实例或真实密钥。
