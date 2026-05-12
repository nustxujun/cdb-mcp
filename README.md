# CDB MCP Server

通过伪终端 (PTY) 控制 Windows CDB 调试器的 MCP 服务器，可供 Cursor、Claude Desktop、VS Code Copilot 等 MCP 客户端调用。

## 安装

需要 Python 3.10+：

```bash
pip install -e .
```

## 配置 CDB 路径

按以下优先级查找 `cdb.exe`：

1. 工具调用时传入 `cdb_path` 参数
2. 环境变量 `CDB_PATH`
3. 系统 PATH
4. 默认路径（按顺序尝试）：
   - `C:\Program Files\WindowsApps\Microsoft.WinDbg_...\amd64\cdb.exe` (WinDbg Preview)
   - `C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\cdb.exe` (Windows SDK)

## MCP 工具

| 工具 | 说明 |
|------|------|
| `start_cdb` | 启动 CDB 会话（启动程序 / 打开 dump 文件） |
| `attach_to_process` | 通过 PID 附加到运行中的进程 |
| `execute` | 发送 CDB 命令并等待输出返回 |
| `read_output` | 读取 PTY 中的待处理输出（不发送命令） |
| `stop_cdb` | 关闭 CDB 会话 |

## 部署

详细的多客户端部署指南见 [DEPLOYMENT.md](DEPLOYMENT.md)。

## 快速开始

```bash
python -m cdb_mcp
```

## 使用示例

```
1. start_cdb(args="-z C:/dumps/crash.dmp")   # 打开 dump
2. execute(command="!analyze -v")             # 自动分析崩溃
3. execute(command="k")                       # 调用栈
4. stop_cdb()                                 # 结束
```
