# scoop-install

Scoop 工具链、target 与可选组件的独立安装和版本管理程序。源码仓库为 [scoop-lang/scoop-install](https://github.com/scoop-lang/scoop-install)，不依赖 Scoop 编译器、LLVM 或 Python 运行。

安装器 `0.6.1` 的 Linux x86_64 和 ARM64 版本在 Ubuntu 22.04（glibc 2.35）上构建和测试。安装的工具链与应用依赖各自的目标环境。下载地址如下。

- [Apple Silicon macOS](https://release.scoop-lang.org/installers/0.6.1/scoop-install-aarch64-apple-darwin)
- [x86-64 GNU/Linux](https://release.scoop-lang.org/installers/0.6.1/scoop-install-x86_64-unknown-linux-gnu)
- [ARM64 GNU/Linux](https://release.scoop-lang.org/installers/0.6.1/scoop-install-aarch64-unknown-linux-gnu)
- [x64 Windows](https://release.scoop-lang.org/installers/0.6.1/scoop-install-x86_64-pc-windows-gnullvm.exe)

[SHA256SUMS](https://release.scoop-lang.org/installers/0.6.1/SHA256SUMS) 提供校验值。将文件命名为 `scoop-install`（Windows 为 `scoop-install.exe`），macOS／Linux 执行 `chmod +x scoop-install`。第一次可用 `./scoop-install toolchain install latest` 安装；之后将管理目录的 `bin` 加入 PATH。安装器版本与 Scoop 工具链版本独立管理。

支持 schema 3 的安装器在 macOS 上使用以下命令。

```sh
scoop-install toolchain install latest
scoop-install toolchain install 0.0.0-dev.20261111 --target x86_64-apple-darwin
scoop-install target add aarch64-apple-darwin
scoop-install component list
scoop-install component add ios
scoop-install default 0.0.0-dev.20261111
scoop-install run 0.0.0-dev.20261111 scoop --version
scoop-install update
scoop-install show
```

不指定 target 时只装宿主默认目标；显式 `--target` 列表取代默认列表。schema 3 默认下载一个宿主工具链和所选目标包。每个目标包含配套系统库、runtime、文档、随附 SDK 及可用的 profiling 变体。`component list` 按当前发行清单列出可选组件，允许列表为空。使用 `component add <name>` 或安装时传入 `--component <name>` 选择所需组件。Windows 的三个 x64 ABI 共用一个宿主工具链。Windows 主驱动代理名为 `sco.exe`。将 `~/.scoop/bin`（Windows 的 `%USERPROFILE%\.scoop\bin`）加入 PATH 后，通过代理运行实际工具链。

新发行可以跨宿主共享全部目标包，旧发行以各版本的清单为准。`target list` 列出当前版本可安装的目标，`target list --installed` 只列已安装项。首次安装仍只取一个默认目标。安装其他目标无需探测外部 SDK，编译、链接和运行的要求因目标而异。升级保留所选目标和新版仍提供的附加组件。已取消的组件留在旧版本中，新组件按需添加。若新版缺少已选目标，安装器在下载工具链组件前列出缺项，并保留旧版和原选择。

版本选择优先级为命令行 `+<version>`、`SCOOP_TOOLCHAIN`、最近的 `scoop-toolchain.toml`、全局 default。缺少版本或项目要求的 target 时显示安装命令，不隐式下载。项目配置示例：

```toml
[toolchain]
version = "0.0.0-dev.20261111"
targets = ["aarch64-apple-darwin"]
```

Apple Silicon 宿主可用 `component add ios` 一起安装设备与模拟器两个目标。也可用 `target add` 单独选择。旧版 schema 1／2 发行继续按其清单安装和更新。

`target list --installed`、`component list --installed` 查询所选版本；`--toolchain <version>` 显式选择。`target remove <target>` 删除目标的系统库、runtime、SDK 和文档。`component remove <name>` 移除所选组件。删除当前默认 toolchain 前先选择另一版本。

每个目标包自带离线 API 文档。首次安装可用 `--skip-docs` 跳过顶层索引生成，后续用 `scoop-install docs --toolchain <version>` 重试。文档失败保留已装工具链并显示重试命令；下载、摘要检查或解包失败不会激活不完整工具链。更新成功后切换 default，保留旧版本供显式删除。

从 `0.5.0` 起，`scoop-install update` 首先检查 `<dist-server>/installers/latest.toml`，发现更高的安装器版本时，下载当前机器对应的二进制，校验大小、SHA-256 和程序报告的版本，再替换当前运行的安装器。新版安装器使用原来的参数、工作目录和环境继续升级工具链，并同步管理目录中的安装器、代理和依赖通知。即使工具链随后升级失败，已经完成的安装器升级也会保留。`--host` 只选择工具链宿主，不改变自身升级所下载的平台。使用 `0.4.0` 及更早版本的用户需要先手动更换安装器一次。

镜像缺少安装器索引、索引检查失败或没有发布当前机器的安装器时，显示提示并继续升级工具链；已经发现新版后，安装器下载、校验或替换失败会停止本次升级。离线验收或只升级工具链时，可使用 `scoop-install update --no-self-update`；`--manifest` 仍只指定工具链索引。

HTTP(S) 索引、安装器二进制和组件归档下载遇到网络错误、超时、HTTP 408／429／5xx 或文件不完整时，最多尝试 4 次，重试前依次等待 1、2、4 秒。每次重试从头下载，失败的临时文件会清理；404 等永久错误、本地文件错误及 SHA-256 校验失败不重试。连接和单次网络读取的超时为 30 秒。

组件下载在交互终端的标准错误输出显示进度条、已下载／总大小和平均速度，重试时重置进度。输出重定向或 `TERM=dumb` 时使用普通文本日志。

`--home`／`SCOOP_HOME` 选择管理目录；`--dist-server`／`SCOOP_DIST_SERVER` 选择镜像（默认 `https://release.scoop-lang.org`）。`toolchain install <version> --manifest <path-or-url>` 消费本地或 HTTP(S) 索引，便于发行验收。独立安装的版本存放在 `toolchains/<version>-<host>`；已有的 `packages/`、`commands/` 和其他用户文件保留。

构建需要 Rust 1.89+ 和 C 编译器，XZ 静态链接。CLI 测试需要 Python 3.11+；测试使用本地 HTTP 服务与真实子进程，不请求线上发行。

```sh
mkdir -p tmp
export TMPDIR="$PWD/tmp" TMP="$PWD/tmp" TEMP="$PWD/tmp"
cargo fmt --all --check
cargo clippy --all-targets -- -D warnings
cargo build
python3 -m unittest discover -s tests
cargo build --release
```

依赖通知嵌入程序并随安装写入 `share/licenses/scoop-install/`；更新 Cargo.lock 后执行 `python3 tools/update_notices.py`。自身二进制发行使用本仓库的 workflow；Scoop 仓库负责工具链组件和 manifest，官网负责 bootstrap。

## 安装器发布

推送 `v*` tag 触发 `.github/workflows/release.yml`；tag 必须与 `Cargo.toml` 的安装器版本一致，例如 `version = "0.6.1"` 对应 `v0.6.1`。发布复用四平台 CI，完成格式检查、lint、CLI 测试和对应 Rust target 的 release 构建；Windows 使用固定版本、校验 SHA-256 的 LLVM-MinGW 构建 `x86_64-pc-windows-gnullvm`。

在仓库的 **Settings → Secrets and variables → Actions** 配置以下值。

| 类型 | 名称 | 内容 |
| --- | --- | --- |
| Variable | `R2_ACCOUNT_ID` | Cloudflare Account ID |
| Variable | `R2_BUCKET_NAME` | `scoop-releases` |
| Secret | `R2_ACCESS_KEY_ID` | R2 S3 API Access Key ID |
| Secret | `R2_SECRET_ACCESS_KEY` | R2 S3 API Secret Access Key |

R2 凭据需要对 `scoop-releases` bucket 的对象读写权限。配置为空或仍以 `PLACEHOLDER` 开头时，上传步骤会明确报错。发布通过 R2 的 S3 API 上传到 `s3://scoop-releases/installers/<去掉 v 的版本>/`，保持上述四个二进制文件名，全部上传成功后再上传 `SHA256SUMS`；相同文件也上传到 GitHub Releases。重新运行失败的发布可重试上传。

发布流程用 `tools/installer_manifest.py` 从四个平台的真实产物生成 `latest.toml`，包含安装器版本和各二进制相对于索引的路径、大小及 SHA-256。稳定版本在全部二进制和 `SHA256SUMS` 上传成功后，最后将该索引发布到 `s3://scoop-releases/installers/latest.toml`，使用 `Cache-Control: no-cache`。预发布版本不会覆盖这个最新稳定版本入口。GitHub Releases 也附带本次生成的索引。安装器索引与根目录用于工具链的 `latest.toml` 独立。

[完整设计](docs/DESIGN.md) · [Scoop 打包设计](https://github.com/scoop-lang/scoop/blob/main/docs/distribution/PACKAGING-DESIGN.md) · [发行索引](https://github.com/scoop-lang/scoop/blob/main/docs/distribution/MANIFEST.md)
