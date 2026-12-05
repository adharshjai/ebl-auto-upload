PCL 数据桥接：Windows 64 位 EBL 测试 U 盘包
==================================================

请先取得仪器负责人和实验室 IT 同意。不要中断仪器控制程序，不要修改仪器设置、网络、防火墙、驱动或原始实验数据。不能安装时，先将已完成的测试文件按实验室允许的方式复制到自己的笔记本，再用自己的 Globus 上传。

这个包是什么
------------
这是本机 Web Bridge，不是公开网站。它包括 ARC 风格网页、Globus / SSH 后端、SQLite 代码、Windows x64 的 Python 3.14 安装程序、Globus Connect Personal 安装程序，以及 Python 3.14 x64 离线依赖 wheels。没有 INTERSECT、Bluesky、仪器控制软件、PclAgent、RAG 模型或 EBL 仿真。AI 入口在页面里，但这个包不包含 AI 依赖和模型，不能视作已部署。

SQLite 是 Python 内置的数据库能力，不需安装 SQLite 服务器、PostgreSQL 或 WSL。包中不包含既有 SQLite 数据库：制作时源电脑的该 SQLite 目录尚未创建。首次初始化将建立空数据库；旧 PostgreSQL 记录不会自动迁移。Python 依赖中仍有 psycopg，因现有回执校验模块会导入它，但 SQLite 不连接 PostgreSQL 服务器。

重要：这不是插上 U 盘就可以全自动上传。需要安装/运行程序、可用的互联网、Globus/VT 登录、二次验证、ARC 访问权限及每台电脑各自的 Globus collection。安装可能需要管理员或实验室 IT 权限；数据不能通过完全离线环境上传。

准备
----
1. 确认电脑为 Windows 64 位 x86/x64，不支持 Windows ARM64、32 位 Windows。联系仪器负责人确认操作和权限。
2. 将 ZIP 完整解压并复制到 EBL 电脑有写入权限的本地目录，例如 Documents/PCL_EBL_Windows_USB_Kit。不要在压缩包预览里直接运行，也不要只拷贝网页文件夹。两个 Bridge 文件夹必须相邻。建议不要从 U 盘直接运行或拔掉运行中的 U 盘。
3. 备好 VT 账号及 Duo，确认用户可在 VT ARC 的 pcl_photonics 项目目录写入；确认一份已完成的、小的、允许测试的数据文件和保存位置。不要把账号密码或 ARC Key 写入文件、聊天或截图。

一、安装 Python 和网页依赖
------------------------
1. 若没有 Python 3.14 64 位，运行包内 python-3.14.10-amd64.exe，按安装界面完成安装；安装选项如需管理员权限请联系管理员。不要覆盖仪器依赖的 Python 环境；Bridge 自己使用独立 .venv。
2. 双击 Setup 目录里的 1_Setup_Bridge.cmd。它查找 Python 3.14 x64，在本包 ARC_SSH_Bridge 下新建独立 .venv，并从 wheels 文件夹离线安装 Python 依赖。显示 Dependencies OK 和 Setup complete 才算完成。
3. 如果提示找不到 Python，先确认安装完成且 Windows Python launcher 或 python 可用；不要更改仪器软件。若已有 .venv 版本不匹配，安装脚本不会删除或覆盖它。

二、安装和设置 Globus Connect Personal
----------------------------------
1. 如果电脑尚未安装，运行 globusconnectpersonal-latest.exe，或由管理员按实验室规定安装。安装包来自 Globus 官方，制作时 Windows 签名验证为有效。
2. 按界面用自己的 VT/Globus 账号登录、完成授权，为此电脑创建或选择自己的 source collection。电脑的 collection UUID 与 Jeremy 笔记本不同，不要沿用旧电脑的 UUID。记下此电脑 collection 的 UUID。
3. 确保 Globus Connect Personal 正在运行；在其 Options > Access 中仅添加并授权测试数据所在目录，避免授权整个磁盘。测试 U 盘或其他目录也必须明确允许。实验室策略可能限制仪器电脑安装或联网。
4. 官方说明：https://docs.globus.org/globus-connect-personal/install/windows/

三、打开并配置网页
------------------
1. 双击 Kit 第一层的 Start_Web_Bridge.cmd，浏览器会打开本机网页，并同时启动已配置的文件夹监听。关闭启动窗口或按 Ctrl+C 会停止本地网页和监听，已提交到 Globus 的任务仍可继续。保持启动窗口运行，不要把带临时会话 key 的网址发给别人。
2. 打开 Settings：填入此电脑的 Globus source collection UUID。ARC collection 为 VT ARC Projects，目标目录必须按现场授权填写，例如 /pcl_photonics/<获准的测试文件夹>。在发送文件前再次核对路径。Globus 路径与 SSH 的 /projects/pcl_photonics/... 不同。
3. 预置的 Search index 和 group ID 来自源电脑的旧配置，只是标识符而不是凭据；登录后必须 Check index，确认仍可用、是要用的 index，且账号有权限。试用 index 可能在创建满 30 天后被清理。不会自动公开或授权文件。
4. Settings 中 Local SQLite 点击 Initialize / check database。数据库位于当前 Windows 用户的 %LOCALAPPDATA%/PCL_SQLite_Catalog/catalog.sqlite3，初始为空，仅此电脑；不是 ARC 共享数据库。

四、小文件上传和查找
--------------------
1. Upload data 选择 Globus Transfer，选一个已完成的小测试文件，登录 Globus。
2. 检查 source collection、目的文件夹和 Review upload 的目标路径，确认同名文件可能被替换；选择新的测试文件名/目录，只有确认后才执行上传。不能覆盖 EBL 数据或他人数据。
3. Activity 中检查传输状态为 SUCCEEDED。SUBMITTED 或 ACTIVE 不是完成。然后用 Open Globus 打开 ARC 目标目录，检查文件。
4. Find data > Register data，选择 SQLite，填写实验名称、仪器 EBL、样品（可选）、准确 ARC 路径，并在确认数据完成后保存。搜索名称检查记录。SQLite 只存元数据与路径，不上传原始文件。
5. 如要测 Globus Search，需额外选择 Globus Search 登记、登录授权并确认 INDEXED。SQLite 与 Search 不自动同步；试用 index 不适合作长期存储。

安全和限制
----------
本包只监听本机 127.0.0.1；不要打开公网、局域网或进行端口转发。其他电脑不能通过此地址访问本机网页。不要将 SQLite 文件放在共享目录供多台电脑同时直接写入。设置页面可备份 SQLite，但它不备份 ARC 的原始文件。SSH 是可选上传方法，需要 OpenSSH、VT 网络或 VPN 与 ARC 账号；SQLite 与 SSH 不必一起使用。

网页手动上传需要确认。自动监听会按配置提交新作业，第一次使用请核对配置中的来源和目标。网页 SQL 查询的是登记信息，不自动保证远端文件还存在，也不代替仪器的安全流程。若 GCP、网络、Duo 或 ARC 权限出错，先记录错误并向管理员咨询，不要反复覆盖、重新提交或修改安全设置。
