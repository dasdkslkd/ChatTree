# 模拟供应商回归验收

模拟服务只收发 OpenAI Chat Completions（聊天补全）协议，不读取或修改 ChatTree 的运行、节点、日志和数据库。新增上下文场景会检查**实际上送的消息**；缺失内容、角色放错或推理字段丢失时返回 HTTP 400，不会无条件回答“成功”。

## 启动与配置

在仓库根目录、已安装后端依赖的 Python 环境中启动服务。开发版用根目录的 `dev.ps1` 启动，以隔离正式数据；也可在已隔离开发目录的环境中使用前端的 `npm run electron:dev`。

供应商地址填 `http://127.0.0.1:8099/v1`，密钥填 `mock`。刷新模型列表后选择 `mock-model`。原生推理场景改选 `kimi-k2.6`：这是本地模拟模型名，用于匹配应用内置的 Kimi 推理历史协议，**不会访问 Kimi 线上服务**。

```powershell
# 终端一：启动模拟供应商；修改服务代码后需要重启此进程
python -m mock_provider --port 8099

# 终端二：按下表需要修改 script，选择压缩、审查、引用或剪枝的校验场景
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8099/__mock__/config' -ContentType 'application/json' -Body '{"script":"test_compact_summary"}'

# 查看实际上送的请求；切换场景前可清除请求日志，不影响 ChatTree 对话
Invoke-RestMethod -Uri 'http://127.0.0.1:8099/__mock__/requests' | ConvertTo-Json -Depth 30
Invoke-RestMethod -Method Delete -Uri 'http://127.0.0.1:8099/__mock__/requests'

# 完成验收后恢复普通默认场景
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8099/__mock__/config' -ContentType 'application/json' -Body '{"script":"test1"}'

# 自动化：本机上游服务由测试自行启动，全部应用数据使用临时目录
python -m pytest backend/tests/test_mock_provider.py backend/tests/test_mock_provider_http_v3.py -q
```

`script` 是现有的默认场景选择器：明确关键词仍优先；压缩和斜杠命令会被应用改写成完整提示词，因此需要指定默认场景。它对整个模拟服务生效，这些场景请逐项验收，结束后恢复 `test1`。

## 可手动触发的场景

每组使用新对话，避免其他场景的历史干扰。正文分片可沿用 `chunk_size`、`inter_chunk_delay_ms` 和暂停参数。

| 检查内容 | 操作 | 必须观察到的结果 |
| --- | --- | --- |
| 自动压缩、父子节点与用量 | 应用设置上下文窗口为 `200000`，模拟服务设置 `script=test_compact_summary`；先发 `test_auto_compact`，完成后在该节点接着发 `test_after_compact` | 第二轮真实调用非流式压缩接口，新增压缩节点位于两轮之间；回复“已从实际请求中读取压缩摘要。”；再发一次后不应重复压缩 |
| 截断并带用量 | 发 `test9 prompt_tokens=123 completion_tokens=17` | 先显示“test9 不完整输出。”，随后失败；刷新仍有正文和唯一末尾状态；用量为输入 123、输出 17、合计 140 |
| 无结束标记断流 | 发 `test10` | 先显示“test10 部分输出。”，随后失败；刷新正文仍在；上游不发送结束原因、用量或 `[DONE]` |
| 输出后的真实超时与自动续写 | 设置 `script=test_stream_resume_tail`；将应用配置 `model_transport.stream_idle_timeout_seconds` 临时设为 `1`，发 `test8 stop_window=30` | 原运行因超时失败，随后创建同节点续写子运行；上游检查前半段和隐藏“继续”请求后，只返回“自动续写的后半段。”；不刷新即可看到两段各出现一次、旧错误状态消失，刷新后保持一致；验收后还原超时和默认场景 |
| 输出中停止 | 发 `test8 stop_window=30`，出现前半段后点停止 | 未发送的后半段不出现；刷新仍保留前半段；末尾只有一个停止状态，运行不再活跃 |
| 工具轮推理续接与重开 | 选择 `kimi-k2.6`，开启思考；工作区 `hello.txt` 内容为 `MOCK_FILE_SENTINEL_HELLO`；发 `test_reasoning_history`，完成后退出并重开应用，沿原节点发 `test_reasoning_replay` | 真实读取文件，工具续接成功；重开后的请求仍带两条助手消息的 `reasoning_content`，回复已读取两轮持久化推理 |
| 技能跨轮继承及分支隔离 | 将本目录的 `skills/mock-history` 复制到开发数据目录的 `skills/mock-history`，重启应用并在项目中启用该技能；发 `test_skill_context $mock-history`；退出并重开后沿原节点发 `test_skill_context 继续`；再编辑首条用户消息为 `test_skill_isolation 继续` 并发送，建立根节点下的兄弟分支 | 前两轮均确认系统上下文包含技能正文，新分支确认不含正文，原分支保留；单独发 `test_skill_context` 不表示续作，不能据此要求继承 |
| 审查命令展开 | 设置 `script=test_review_context`，发送 `/review MOCK_REVIEW_TARGET` | 回复已读取展开后的审查指令；请求最后一条用户消息是完整审查提示词，历史界面仍显示原命令 |
| 引用命令展开 | 先发 `echo:MOCK_REFER_SOURCE`，复制该节点标识；设置 `script=test_refer_context`，编辑首条用户消息为 `/refer node:节点标识 MOCK_REFER_QUESTION` 并发送，建立兄弟分支 | 回复已读取引用上下文和本轮问题；引用作为系统消息出现，本轮问题已展开；历史界面保留原命令，原分支不被覆盖 |

压缩用量是可控的供应商报告值：首轮合计 `180000`，压缩请求 `42`，续聊 `15`；第二轮分支累计应为 `180057`，活动上下文为 `15`。这用于稳定触发阈值，不代表请求真的含有十八万词元，也不是性能压测。

自动压缩后，不刷新就应看到第二轮消息、回答和用量更新，压缩节点位于两轮之间；刷新后应保持一致。目前桌面没有手动压缩入口，也没有 `/compact` 命令，不能把输入它后触发的自动压缩算作手动验收。手动压缩由现有 `POST /api/v1/conversations/{对话标识}/compact` 接口提供，接口回归由 `test_http_manual_compact_keeps_reported_summary_usage` 覆盖，不计为桌面验收通过。

断流场景模拟的是 HTTP 响应提前结束且缺少协议终帧；它不模拟操作系统级连接重置。上游未返回用量时，应用可能保存已有估算值，不应将它解释成供应商计费值。

## 剪枝摘要大分支验收

设置 `script=test_prune_summary`。在同一个根节点下建立 11 个子分支：首轮发送 `echo:` 加超过 6000 字的正文，随后反复编辑首条用户消息并发送不同正文，生成兄弟分支，不覆盖原分支。这样用户正文和回显回复在各自截取 6000 字后，合计仍超过现有 120000 字摘要预算；无需调低生产常量。

切到树视图，右键根节点，选择“生成剪枝摘要”，填写 `focus storage` 并确认。请求日志中应出现 11 次分支摘要和 1 次合成摘要，均为异步流式请求（`stream=true`）；每条分支摘要形如 `MOCK_BRANCH_DIGEST 节点标识`，标识取自真实请求。合成请求应携带全部 `branch_digests`（分支摘要），不再携带原始分支包；最终摘要含 `MOCK_PRUNE_SUMMARY`。

摘要只在完整生成成功后保存。页面不刷新即可看到独立的“从此处引入剪枝摘要”标记，展开后显示正文、来源节点和覆盖说明；不显示命令用户气泡或助手回执，也不进入“已处理”折叠。摘要来源与挂载位置始终是选定的节点：对非根节点生成时，标记位于该节点原有输出之后、后代消息之前；本例选择根节点，因此标记位于分支历史开头。重复生成会保留各次成功标记，模型上下文只注入最新成功摘要，其他分支不受影响。重新加载后保留分支关联和用户指导；当前分支排在最前，其余顺序遵循应用现有规则，运行结束不切换当前叶节点。

此场景专门验证超过预算的分支摘要路径。直接输入 `test_prune_summary` 不满足结构化摘要请求契约，应报错；小对话通过正式摘要入口可以成功生成，但不会触发分支摘要阶段，不能代替本项验收。

## 剪枝摘要停止验收

在已有子分支的节点上，通过树菜单生成摘要，或在消息框发送 `/prune-summary node:节点标识`。使用上面的配置接口分别准备以下场景：

| 停止阶段 | 模拟服务配置 | 操作 |
| --- | --- | --- |
| 首包等待 | `script=test_prune_summary`、`first_token_delay_ms=30000`，其他延迟为 0 | 发起摘要后立即点击“终止生成” |
| 正文输出中 | `script=test_prune_summary`、`chunk_size=1`、`inter_chunk_delay_ms=500`、`first_token_delay_ms=0` | 请求开始数秒后，移出消息框焦点，按 Esc；上游逐字输出不应被提前显示为已提交摘要 |
| 限流重试中 | `script=test6`、`fail_first=1000`，所有延迟为 0 | 发起摘要后立即点击停止，再恢复 `script=test_prune_summary`；后端不能继续重试或提交晚到摘要 |

三种场景均应正确进入取消终态，只显示一个“已停止”，摘要标记数量不增加，侧栏不再活跃；刷新后旧摘要和普通消息保持完整。摘要运行期间不阻塞普通聊天；切换节点后，摘要结束也不能抢回焦点。数据库中的运行应已提交为取消状态，没有本次剪枝摘要记录。既有正式接口测试 `test_http_prune_summary_stop_cancels_provider_and_discards_summary` 同时验证生产任务释放、连接关闭及停止后请求数不再增长。

验收后恢复模拟服务原配置，包括默认场景 `test1`、`fail_first=1`、`chunk_size=8`、首包及分片延迟为 0；使用过自定义字符速率或空闲间隔时也恢复原值。成功路径仍应能重新生成摘要。

## 自动化证明的范围

- 协议层检查正文分片、结束原因、独立用量尾帧、非流式用量、无终帧断流，以及缺失或错放上下文时的拒绝。
- 正式接口层通过真实模型适配器访问本机上游，检查自动压缩子运行、预留节点重挂、焦点、累计用量、异常正文、原生命令展开和剪枝分支关联。
- 推理和技能测试会关闭全部运行器，再从同一磁盘目录重建应用后继续请求，不依赖旧管理器内存。
- 缺失摘要的反例验证：上游拒绝后不能产生虚构的助手正文；精简请求参数重发也不能绕过校验。
- 同秒排序和数据库子树深度等内部不变量继续由既有存储测试负责；模拟供应商不伪造后端时钟或直接改库。

这些是本地协议行为回归，不替代真实供应商线上兼容性或真实桌面视觉验收。
