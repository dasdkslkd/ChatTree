# ChatTree Frontend

前端由本地 launcher 绑定到一个不可变的 Profile。先从仓库根目录启动 launcher：

```powershell
$env:CHATTREE_CLIENT_PORT='8000'
python -m client_launcher
```

开发前端时，在另一个 PowerShell 窗口运行：

```powershell
$env:VITE_LAUNCHER_PROXY_TARGET='http://127.0.0.1:8000'
npm --prefix frontend run dev
```

launcher 打开的第一个标签页使用 `http://127.0.0.1:5173/s/local`。每个额外标签页都使用其准确的 Profile ID，例如 `http://127.0.0.1:5173/s/<profile-id>`。

Profile 路径支持对话、节点和运行深链接：

```text
/s/<profile-id>
/s/<profile-id>/c/<conversation-id>
/s/<profile-id>/c/<conversation-id>/n/<node-id>
/s/<profile-id>/r/<run-id>
```

根路径 `/` 会被有意拒绝。查询参数和 URL hash 不属于深链接契约，也会被拒绝。Vite 只代理到 launcher 的 `8000` 端口，不会直接访问 Profile 后端的 `8001` 端口。

`8000` 只用于上述前端开发组合。Launcher 默认让操作系统分配空闲端口，桌面应用从子进程的就绪消息取得实际地址，不依赖固定端口。

## 文件预览

文件浏览器支持网页、图片、PDF（便携文档格式）、新版文字文档 `.docx`、新版演示文稿 `.pptx`，以及浏览器支持编码的音视频。旧版 `.doc`、`.ppt` 不提供内置预览。

办公文档由前端按需加载 `docx-preview`（文字文档渲染库）和 `@aiden0z/pptx-renderer`（演示文稿渲染库），无需安装办公软件，也不会上传到第三方转换服务。预览样式与应用隔离，禁用文档脚本和外部媒体。演示文稿为静态预览，不播放幻灯片动画或切换效果；字体使用本机可用字体。

文件更新后自动刷新；文件未变化时保留当前预览和播放进度。隐藏文件面板或页面时暂停音视频，重新显示不会自动播放。

## 集成终端

右侧“终端”页签可新建多个独立终端，从当前项目目录启动；未选择项目时使用后端用户主目录。下拉列表切换终端，工具栏支持重命名、清屏和关闭。方向键、补全、中文输入、复制粘贴及 Ctrl+C（中断）由真实伪终端处理。

终端属于当前后端服务，不属于某条对话。切换对话、收起侧栏或刷新页面不会结束进程；关闭终端会终止其子进程并移除输出。停止后端会回收全部终端，重启不会恢复旧进程。终端直接使用后端账户权限及项目开发环境，不经过模型工具审批。

前端使用 xterm.js（终端渲染组件）；Windows 使用 ConPTY（系统伪终端）和项目已有的 PowerShell 7，Linux/macOS 使用系统交互式命令解释器。依赖已加入项目清单及打包配置。通信复用现有连接鉴权，输入按顺序发送，输出按游标续接；每个会话保留最近约 1 Mi 字符供重连，超出后重置显示并回放保留部分。前端仅订阅当前可见终端，其他终端由后端持续读取输出。
