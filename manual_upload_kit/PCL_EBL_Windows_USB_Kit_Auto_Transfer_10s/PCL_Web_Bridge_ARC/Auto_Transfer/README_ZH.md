# EBL 文件夹自动上传

## 在这台笔记本上使用

1. 保持 Globus Connect Personal 运行，双击 Kit 第一层的 `Start_Web_Bridge.cmd`。它会打开网页并在同一个进程里监听文件夹。要停止本地网页和监听，在启动窗口按 Ctrl+C 或关闭该窗口。只关闭浏览器标签页时，监听仍会继续。
2. 本机的 `config.json` 已选择 `D:\PCL\PCL_Data`。每个监听目录首次启动时，会把已有的一级子文件夹名称存为基线。将一组完整数据以**新名称**放进这个目录。每组占一个文件夹，可以有子目录；直接放在根目录的散文件会跳过。重启沿用基线、已提交的任务和登记状态，停机期间新出现且仍在的文件夹也能发现。
3. 本版本每 5 秒递归检查文件名、大小和修改时间。非空文件夹连续 10 秒没有变化后，程序生成文件清单并在提交前复核，然后通过 Globus 递归上传整组。第一次有任务时可能打开浏览器，请完成本次授权。手动网页与此窗口的登录会话独立。
4. 当前这台电脑的目标为 `/pcl_photonics/raman_test_20261112/`。每次新上传都在目标目录下保留原文件夹名。如果目标已有同名文件夹，自动上传会停止向该目录写入。旧版上传记录在 Activity 中显示原文件夹名，Open in Globus 仍打开原来的 UUID 目录。在 Kit 第一层运行 `.\Start_Web_Bridge.cmd status` 可看作业、Globus 任务 ID 和错误，也可以在 Globus Activity 用任务 ID 核对 `SUCCEEDED`。

在网页的 Settings 中，Auto Transfer 显示当前监听路径和任务状态。点击 Open destination in Globus 可看 ARC 目标目录；要看某一组数据，在该组记录上点 Open in Globus，可通过 Receipt、Check status 和 Events 查看回执、远端状态和事件。点击 Choose watch folder，在 Windows 窗口中选择存放各组实验的上一级目录。选好后会立即保存并切换监听，无需再次点击 Save web settings。首次监听某个目录时会跳过其中已有的作业。再次选择曾经监听过的目录时会沿用它原来的记录。如果旧目录还有待处理的作业，请先让它们完成，再切换目录。所选路径需要在本机 Globus Connect Personal 的访问范围内。轮询和静默时间分别由 `interval_seconds` 和 `quiet_seconds` 设置。

**完整性。** 静默时间只能判断暂时没有写入。要避免长时间暂停的复制让半批文件提前提交，先在同一磁盘的监听目录外完成整组复制，再将整个文件夹移进来。提交后保持原文件夹不变，直到任务完成。每组使用新的文件夹名，已经作为基线或归档的名称会跳过。

## 接 Eric 的 FTP 脚本

FTP 可先写入监听目录外的同盘暂存位置，整批下载成功后再把作业文件夹移入监听目录。也可以把配置项 `detection` 改成 `markers`，由 FTP 成功分支调用 `Kit 第一层的 Start_Web_Bridge.cmd mark-ready "完整作业文件夹"`。在 `folders` 模式下，新文件夹直接进入检测，无需生成标记。

## 配置与恢复

在其他电脑上使用时，从 `config.example.json` 建立该机的 `config.json`，填写本机来源 collection、已授权的 ARC 目标和监听目录。启动程序需要 Kit 自带的 Bridge Python 环境。任务状态保存在当前 Windows 用户的 `%LOCALAPPDATA%\PCL_EBL_Auto_Transfer` 下。相同来源和目标可以继续跟踪已有的 Globus 任务；终止或内容改变的任务在 status 中显示 FAILED 或 REVIEW。
