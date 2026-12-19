<img src="assets/icon.svg" width="64" height="64" alt="">

# DroidDeck Offline

把官方 DroidDeck 稳定版打成可重复构建的离线 APK：首次运行不依赖 DroidDeck 下载站，直接复用上游的初始化、安装与校验流程，从 APK 内安装 Linux rootfs、DroidDeck-Proton 和 ARM64 Steam 客户端必需包。Steam 自身仍可正常联网登录、更新与下载游戏；APK 不包含 Steam 账号数据，也不包含 KDE/桌面包。

本仓库只包含流水线、补丁、固定清单和测试；**不提交含 Steam 的产物、明文中间文件或凭据**。Release 目标固定为当前仓库，工作流只使用 `github.repository` 与内置 `github.token`，不需要跨仓库目标、确认变量或额外 PAT。工作流只跟踪官方 `catalog.json` 的最新正式 Stable，每天 UTC 00:00（北京时间 08:00）定时检查并自动构建、签名、发布到当前仓库 GitHub Releases；手动触发默认 `publish`，也可选择 `verify-only` 只构建、签名并验证。没有新正式版则跳过；不提供 Preview 或 PR 测试版构建入口，历史发布物保留。按实际 Release 去重，已验证但未发布的正式版会补发。没有签名密钥时，经过完整校验的 unsigned APK 只作为明确标注的预发布交付，不冒充可安装正式包。

## 固定版本与产物

`config/pinned.json` 保存默认固定源（stable 基准与固定资源）；自动和手动工作流以及 `ddoffline watch` 从官方 `catalog.json` 读取最新正式 Stable，不会只锁死 pinned 旧版；`catalog.json` 中缺失或损坏的 Preview 字段会被忽略，不影响 Stable。实际构建时 `watch` 规划出的真实版本名、`versionCode`、上游 tag、发布 tag 和 commit SHA 会一并传入构建环境（`DROIDDECK_VERSION_NAME`、`DROIDDECK_VERSION_CODE`、`DROIDDECK_UPSTREAM_TAG`、`DROIDDECK_BUILD_TAG`、`DROIDDECK_SOURCE_COMMIT`），并写入离线清单、Gradle `versionName/versionCode`、APK 检查、签名预检和发布说明。`pinned.json` 中的固定资源（rootfs、Proton、两个 pack、Steam 清单与 17 个包）是 APK 内容校验的可信基准。

当前固定（见 [`config/pinned.json`](config/pinned.json) 与 [`config/channels.json`](config/channels.json)）：

| 项目 | 固定值 |
| --- | --- |
| 上游 DroidDeck | `0.8.0085`，commit `2934f5b96a007afd4184a5e9f746e4599c1a9ca9` |
| 基础 rootfs | `ubuntu-r1-rc7`，308,229,918 字节，SHA-256 `f618a681...218aa0a4` |
| DroidDeck-Proton | `DroidDeck-Proton-11-19.1-aarch64.tar.gz`，672,737,706 字节，SHA-256 `7f5604de...e19b879` |
| Steam ARM64 客户端 | `steamdeck_publicbeta` build `1793740892`，按 Valve 清单选择 `*_all` 与 `*_linuxarm64_linuxarm64` 共 17 个包（362,175,448 字节） |
| Add-on packs | proot `7800e188...8acea394`，directaudio `fd65f0c1...83efa7e` |
| 官方 APK 来源 | `Droid-Deck/DroidDeck-CI` 的 `catalog.json`（只读查询，不在本仓库发布） |

当前只有 `stable` 是构建/发布通道；`config/channels.json` 保留三个通道的包名、历史 tag 前缀、签名 secret 前缀和保留策略，用于识别既有历史发布物、正式版去重和签名证书隔离。Preview 和 PR 测试版不再提供构建入口。

| 通道 | 包名 | 当前行为 | 保留 |
| --- | --- | --- | --- |
| `stable` | `com.droiddeck.offline` | 每天 UTC 00:00（北京时间 08:00）定时检查官方 `catalog.json` 最新 stable，自动构建、签名并发布；手动默认 `publish`，可选 `verify-only` | 全部 |
| `preview` | `com.droiddeck.offline.preview` | 历史通道；不提供构建入口，仅保留历史发布物并按既有策略保留最新 7 个 | 最新 7 个 |
| `tests` | `com.droiddeck.offline.tests` | 历史通道；不提供构建入口，仅保留历史发布物并按既有策略保留最新 3 个 | 最新 3 个 |

### 离线包内安装与恢复

真实源码补丁位于 [`patches/`](patches/)，在构建时按序应用到上游源码：

- `app/build.gradle`：`applicationId`、`versionName`、`versionCode`、构建 tag 可由环境变量/规划元数据指定（离线构建缺少版本元数据时直接失败）；关闭 release testkey 签名（由隔离签名阶段签名）；启用 `OFFLINE_BUILD`；把 `.zip/.gz/.gzip/.zst/.xz/.tar` 设为不压缩资源；离线构建也打包 `app/build/packs`。Proton 离线包以 `offline/proton.tar.gzip` 暂存（AGP 在合并 assets 时会自动 gunzip 任何 `.gz` 文件，展开后的 2 GB+ tar 会使 `compressReleaseAssets` 失败）；`offline/manifest.json` 的 `proton.asset` 记录该实际路径。
- `OfflineBundle.kt`：只负责从 APK assets 读取并**流式校验 SHA-256/大小**，再原子写到应用目录；不修改上游安装逻辑。
- 基础 rootfs：`LinuxRuntimeInstaller` 仍执行上游的版本标记 `.version`、校验、解压、`.new/.old` 交换、用户数据搬运和中断恢复；仅把“下载”阶段替换为从 APK asset 校验复制。
- DroidDeck-Proton：`ProtonExtras` 仍执行上游对 tar 包的校验和 `droiddeck-proton-extra` 安装；内置包作为固定 release，离线首启自动预取并安装，不访问 GitHub API。
- Steam ARM64：`SteamClientPrefetch` 先校验并展开内置清单与 17 个包到应用目录，再调用上游 `droiddeck-steam-install`；该脚本被补丁为使用 `DD_OFFLINE_STEAM_DIR` 本地包、跳过缓存下载阶段，仍负责逐包 SHA-256 校验、解压、`package/droiddeck-installed` 标记与 `.unpacked` 断点恢复。安装成功后清理临时展开目录；失败时失效标记，下次从 APK 重新展开。
- 安装标记：rootfs `.version`、AddonPack `.complete`、Proton `toolmanifest.vdf`/可执行检查、Steam `package/droiddeck-installed` + `steamrtarm64/steam`。已有且完整的标记会跳过重复安装；缺失、损坏或不完整时会重试或修复。离线模式禁止 AddonPack 回退到网络下载。
- 禁用官方 APK 更新：`AppUpdates.init/installed/hasUpdate/refresh`、`UpdateWatch`、`SelfInstaller` 在离线构建中不访问官方更新目录、不提供更新并拒绝自安装；运行时自动更新也只会得到内置 rootfs 版本，不会联网替换。
- 上游 `tools/build_local.sh`：离线构建读取 `app-release-unsigned.apk`，跳过上游 testkey 签名与验证，输出未签名 APK 交给隔离签名阶段。
- 保留 Steam 联网登录：只移除安装阶段对 Valve CDN 的依赖，不改 Steam 的网络权限、登录或运行参数；不打包 `loginusers.vdf`、`ssfn*`、`userdata/` 等账号数据。

## 目录结构

```text
config/pinned.json        固定上游版本、资源 URL/SHA-256/大小、Steam 清单块
config/channels.json      三个通道的包名、环境名、签名 secret 前缀、保留数量（含历史 preview/tests）
patches/*.patch           针对上游源码的统一 diff（已按序应用到固定 commit）
src/droiddeck_offline/    配置、Steam 清单解析、资源获取校验、源码导出/打补丁、
                          离线 assets 暂存、构建器封装、APK 检查、隔离签名、当前仓库发布、watch 规划、CLI
scripts/run_isolated_build.sh  在无凭据的一次性容器内执行构建
docker/Dockerfile.build   非 root 构建容器模板（Android SDK/NDK、交叉工具链、clang-18/lld-18、共享 /opt/rust 与 /opt/uv，无宿主 docker socket）
.github/workflows/        ci.yml（测试/上游集成）、offline-release.yml（定时自动发布、手动发布与可选验证）
tests/                    单元测试 + 上游补丁/Steam 离线脚本集成测试
```

`uv` 管理 Python 环境：`pyproject.toml`、`uv.lock`、`.python-version` 已固定；本地与 CI 文档统一使用：

```bash
uv sync --locked
uv run --locked ddoffline verify-config
uv run --locked pytest -m "not integration"
uv run --locked ruff check src tests
uv run --locked mypy src tests
```

上游补丁与离线 Steam 脚本的真实集成测试（默认跳过，需要网络或本地上游镜像）：

```bash
# 可选：指定本地上游 git 仓库，避免重复联网
DDOFFLINE_UPSTREAM_LOCAL=/path/to/DroidDeck \
  uv run --locked pytest -m integration tests/test_upstream_integration.py
```

## 本地可重复流水线

资源缓存（内容寻址、下载后校验、损坏自动重下）必须在源码仓库之外，默认 `~/.cache/droiddeck-offline`：

```bash
# 获取并校验 rootfs、Proton、packs、17 个 Steam 包（约 1.07 GB 压缩数据）
uv run --locked ddoffline fetch --cache-dir ~/.cache/droiddeck-offline

# 导出固定上游 commit、按序打补丁、暂存 assets，再调用上游构建
uv run --locked ddoffline build \
  --channel stable \
  --work-dir /tmp/ddoffline-work \
  --cache-dir ~/.cache/droiddeck-offline \
  --out-dir /tmp/ddoffline-out \
  --force
```

`build` 默认执行上游 `bash tools/build_local.sh`（构建脚本会通过 `DROIDDECK_OFFLINE_BUILD/CHANNEL/APPLICATION_ID/VERSION_NAME/VERSION_CODE/UPSTREAM_TAG/BUILD_TAG/SOURCE_COMMIT` 等环境变量生效）。工作流内的构建在一次性非 root 容器中运行：`docker/Dockerfile.build` 已预装交叉工具链（含 `gcc-10-multilib/g++-10-multilib`、`gawk`、`patch`、`openssl`、`clang-18/lld-18`、MinGW、Go、JDK 17、Android SDK/NDK）并把 Rust/cargo-ndk、uv 放在所有用户可读的 `/opt` 工具链目录，不依赖 `/root`，同时通过 `/etc/profile.d` 保证 `bash -lc` 登录 shell 也能找到工具链；镜像此外从 Ubuntu 24.04 提取 clang-18 18.1.3 / LLD 18.1.3 到 `/opt/ubuntu-clang`（`/usr/local/bin/clang++-18`、`ld.lld-18`），用于需要该版本才能复现固定哈希的上游 DSP 构建。`docker/fake-docker.py` 把上游 `docker run` 内层命令映射为容器内非特权原生执行；离线补丁在预装依赖已就绪时跳过来自上游的 `apt-get`/`chown`，并把 Gamescope、Steam 清单 bundle 和 revokable esync index 改为公开 HTTPS 直下（bundle 校验固定 SHA-256，index 校验上游签名公钥），不要求 `gh` 凭据，也不向构建容器传递任何凭据。本地使用需按上游 README 准备等价工具链。也可以只验证源码补丁与暂存结果：

```bash
uv run --locked ddoffline export --work-dir /tmp/ddoffline-src --force
```

或对已有 APK 做离线内容与签名检查（`--commit/--tag/--version/--version-code/--upstream-tag` 应与该次规划一致；未传时按 `config/pinned.json` 的 stable 基准校验）：

```bash
uv run --locked ddoffline inspect \
  --apk path/to/app-release-unsigned.apk --channel stable \
  --commit 2934f5b96a007afd4184a5e9f746e4599c1a9ca9 --tag offline-stable-0.8.0085-2934f5b96a00 \
  --upstream-tag 0.8.0085 --version 0.8.0085 --version-code 22
```

构建完成后，`/tmp/ddoffline-out/build-meta.json` 记录补丁列表与摘要、离线 manifest 摘要、APK 摘要、包名、真实版本/`versionCode`/tag/commit 和资源版本；产物不写入源码仓库。

## 资源校验

- `ResourceStore` 以 SHA-256 为缓存键，先写临时文件，校验大小与 SHA-256 后原子替换；缓存命中也会重新校验，损坏则重下。缓存路径若位于源码仓库内直接报错。
- Steam 清单由固定清单块（Valve `manifest_sha256`、版本号和 17 个块的文件名/SHA-256/大小）确定性重建为 Valve 文本格式，再交给上游 `droiddeck-steam-install` 解析；阶段清单同时校验自身 SHA-256。
- 校验失败会删除临时文件并安全失败；不完整/陈旧暂存不会被当作成功。

## APK 检查

`ddoffline inspect` 使用 Android build-tools 的 `aapt` 与 `apksigner`，并对照 `config/pinned.json` 的可信配置与规划元数据检查 ZIP 内容：

- CLI 构建、签名、检查和发布入口只接受 `stable` 与包名 `com.droiddeck.offline`；`config/channels.json` 的三个通道配置仍保留用于历史发布物解析与签名隔离；
- APK badging 的版本名、`versionCode` 必须等于规划值；离线清单中的 `build.upstreamTag/version/versionCode/commit/tag` 与 `upstream.*` 必须完全等于可信配置+规划元数据重建的清单，伪造、旧固定值或不一致的清单一律拒绝；
- 对全部资源做流式读取并校验大小与 SHA-256：rootfs、Proton、Steam manifest 与 17 个包，以及 `assets/packs/{proot,directaudio}.tar.zst` 两个 pack；拒绝重复 ZIP 条目、缺失/额外离线资源、尺寸或摘要不符、损坏/CRC 错误的条目；
- 禁止出现 `loginusers.vdf`、`ssfn*`、`userdata/`、`desktop-kde`、`kde-*`、`local.vdf`、`steam.pid`，以及 `.env`/`local.properties`/密钥文件；
- 签名 APK 必须通过 `apksigner verify --min-sdk-version 26`，且只有一个预期 SHA-256 签名证书；
- 同一完整检查在 `ddoffline sign` 加载签名密钥/签名前以及 `ddoffline publish` 创建 release 前都会强制执行，规划元数据通过 `--version/--version-code/--commit/--tag/--upstream-tag` 传入。

## 签名与当前仓库发布

### 无前置仓库配置

- Release 目标固定为 `github.repository`，API 与 `gh` 只使用内置 `github.token`。`watch` 仅有 `contents: read`，`publish` 仅有 `contents: write`（仅发布 Release）。
- 本地使用相同入口时设置 `GITHUB_REPOSITORY=owner/repo`，并用 `GH_TOKEN`（或次优先级 `GITHUB_TOKEN`）提供当前仓库凭据。旧的跨仓库目标、确认变量和专用 release token 不再读取。
- 每次发布 job 都直接从 [`docker/Dockerfile.build`](docker/Dockerfile.build) 构建本次运行专用的本地镜像，不拉取预置镜像、不推送镜像，也不需要 registry 凭据。
- 可选的 `DDOFFLINE_SIGNER_SHA256` 用于强制比对通道签名证书 SHA-256。

### 可选正式签名与 unsigned 预发布

当前构建/发布入口只使用 `offline-stable` 环境和稳定版签名 secret（历史 `offline-preview`/`offline-tests` 环境与发布物保留，但不用于新构建）：

- `DDOFFLINE_SIGNING_KEYSTORE_B64`（PKCS12 base64）
- `DDOFFLINE_SIGNING_KEYSTORE_PASSWORD`
- `DDOFFLINE_SIGNING_KEY_ALIAS`
- `DDOFFLINE_SIGNING_KEY_PASSWORD`

四项全部存在时，工作流执行原有正式签名流程：签名前检查 unsigned APK，使用隔离密钥完成 `zipalign`/`apksigner sign`，再要求 `apksigner verify` 和唯一预期证书通过，正式 stable 不作为预发布；签名步骤只在默认分支运行。四项全部缺失时，不跳过构建或检查，而是交付已通过可信清单、全部资源摘要、包名、版本和元数据校验的 **unsigned APK**；发布时 Release 强制为 prerelease、`latest=false`，标题、备注、`release-meta.json` 均明确标记 unsigned，且不提供直接安装指引。只配置部分密钥会失败，不会静默降级为 unsigned。

构建容器始终不接收签名或发布凭据。发布模块分页检查既有 Release 的 `offline-signer:`，拒绝跨通道复用签名证书；历史 preview/tests 发布物中的 signer 也参与隔离检查。发布 job 和本地发布入口均串行化，避免首发检查竞态。

### GitHub Actions 工作流

- `schedule: cron "0 0 * * *"` 每天 UTC 00:00（北京时间 08:00）检查官方 `catalog.json` 的最新正式 Stable，忽略缺失或损坏的 Preview 字段，自动构建、签名并发布到当前仓库 Release。只按实际 Release 历史对正式版去重（同一 commit 不重复发布），没有新正式版则跳过；不写回配置文件或自动提交仓库。
- 手动 `workflow_dispatch` 默认 `mode=publish`，构建、签名并发布；选择 `mode=verify-only` 时只构建、签名和验证，不上传或创建 Release。两种模式都从官方 `catalog.json` 读取最新正式 Stable，不再使用 `config/pinned.json` 锁死旧版；`verify-only` 以空发布历史规划最新稳定版以执行手动构建验证，`publish` 按实际 Release 去重并在无新正式版时跳过。不提供 preview 或 PR/tests 入口。`watch` 与 `publish` 都只在默认分支运行，签名步骤额外受默认分支保护；`verify-only` 在配置签名密钥时同样执行签名校验。
- `watch` 只规划去重后的 stable matrix，输出真实 `version/version_code/tag/commit/upstream_tag`；发布运行按实际 Release 去重，因此已验证但未发布的正式版会被补发。手动 `verify-only` 默认不因既有 Release 跳过构建验证。
- `publish` 先用本地构建的一次性 Docker 容器执行真实上游构建和 `ddoffline inspect`，只挂载只读仓库与临时 work/cache/out 目录，不传递 token、签名密钥或宿主 Docker socket。随后主机步骤只运行本仓库的签名/发布 CLI，不执行上游代码。
- 发布前检查 APK、清单、规划元数据、签名状态和重复标签。发布后正式 stable 不自动删除；历史 preview/tests 发布物仍按既有保留策略（最新 7 个 preview、3 个 tests）处理，不相关标签不动。
- 工作流不使用 artifact/cache 中转或 `pull_request_target`；临时明文构建目录在结束时删除。`.gitignore` 与 `.dockerignore` 排除产物、中间目录、缓存和密钥文件。

## 已知限制与验收

本地已验证：

- `uv sync --locked`、`ruff`、`mypy`、全部单元测试通过（含非 root 工具链/profile、公开直下与摘要/签名校验、仅规划最新正式 Stable 且忽略缺失/损坏 Preview、正式版去重与更新稳定版、手动 `publish`/`verify-only` 路径、全部 APK 资源流式校验与伪造/重复/损坏拒绝、发布串行化与分页历史回归）；
- 6 个补丁可干净应用到固定稳定版 `2934f5b9...` 和当前上游 main 快照 `a2b00854...`；
- 在真实上游源码上运行上游 `tools/tests/test_steam_install.py` 通过；
- 补丁后的 `droiddeck-steam-install` 在禁用 `curl` 的离线测试中完成安装、标记跳过重装、坏包不写标记并可从 APK 重新展开修复；
- 已用真实固定上游源码（带子模块与补丁）、真实暂存离线 assets、JDK 17 + Android NDK `30.0.16248370` 本地通过 `:app:compileReleaseKotlin` 与 `:app:compileReleaseJavaWithJavac`（`-PskipRust=true`，仅验证编译，不是完整 APK 打包）；
- 固定清单中的全部资源已通过 `ddoffline fetch` 实际下载并逐项校验（rootfs 308,229,918 字节、Proton 672,737,706 字节、两个 pack、17 个 Steam 包共 362,175,448 字节；校验和全部与 `config/pinned.json` 一致），暂存目录只含离线清单允许的文件，不含账号/KDE 资源；
- 已实际构建 `docker/Dockerfile.build` 镜像并在非 root 用户（uid 1000）下验证工具链可用（Ubuntu clang-18 18.1.3、LLD 18.1.3、gcc-10 10.2.1、Rust/cargo、uv 0.13.9、CMake 3.22.1、OpenJDK 17）；使用该镜像、固定上游源码（含子模块）与固定缓存资源完整执行离线 `tools/build_local.sh`（含交叉编译与 Gradle `assembleRelease`），产出 1,534,104,459 字节的 unsigned APK（SHA-256 `d1f2d9b89d0d07989efd41a16e05630a7c781f003a49483969f3c32ddb8f8841`），并通过 `ddoffline inspect` 对真实 APK 的完整资源、可信清单与规划元数据校验（unsigned 产物未要求签名，`signer_sha256` 为空）；
- 已使用持久 stable 签名密钥（证书 SHA-256 `24cf0b11df2e692a53b953b3699826968a250ca9107a99a80cd2cc5bf9ac1a2c`）对上述 unsigned APK 完成 `zipalign` 与 APK Signature Scheme v2/v3 签名，并通过 `apksigner` 与 `ddoffline inspect` 校验，签名后 APK 为 1,534,177,686 字节（SHA-256 `ad526e57738d13d95d389efc64845b559088dc4a22f8cc1b91760a680a8e9e57`）；密钥与加密备份保存在仓库外用户私有路径并已配置到当前仓库 Actions 环境。

限制/缺口（按实际配置补齐）：

- 完整 APK 构建继承上游重工具链（Docker、NDK、Rust/Go、MinGW 等）；Actions 每次从 `docker/Dockerfile.build` 构建本地镜像，因此首次运行需要较长构建时间和足够磁盘，但不创建或推送远端镜像。工作流会清理无关宿主工具与 Docker 构建缓存，并在 APK 校验后删除构建镜像；最终签名/检查所需的 Android build-tools 和 Java 会保留。本地完整构建已验证 stable 基准的 unsigned APK 及签名验证；当前仅提供正式版构建入口，历史 preview/tests 配置与发布物保留用于兼容识别，未进行真机安装验收。
- 离线 Steam 包固定为 `steamdeck_publicbeta` build `1793740892`，暂时不随线上频道自动更新；更新需刷新 `config/pinned.json` 并重新验证。Steam 正常联网登录本身需要设备联网。
- 不包含 Steam 账号、`userdata`、KDE/桌面或可选商店包；Steam 首次运行后仍会按既有机制联网更新客户端/游戏。
- 首次运行需要约 6–8 GB 可用空间（APK 本地约 1.2 GB + 临时校验复制 + 解压后的 rootfs/Proton/Steam）。失败时保留上游的 `.new/.old` 恢复与标记语义。
- 持久 stable 签名密钥仅保存在仓库外用户私有位置，并以 GitHub Actions environment secret 提供给 `offline-stable` 环境；未配置签名密钥时正式版只交付明确标注的 unsigned 预发布，`verify-only` 不创建 Release。历史 `offline-preview`/`offline-tests` 环境和发布物保留，但当前工作流不再使用它们构建新版本。签名完成不等于已完成真机安装验收。
- 上游未来版本若改动补丁上下文，`ddoffline build` 会在打补丁阶段明确失败，需要更新 `patches/` 后重跑集成测试。

## 许可与来源

- 上游 [Droid-Deck/DroidDeck](https://github.com/Droid-Deck/DroidDeck) 为 GPL-3.0；本仓库的源码补丁按同一许可提供，不包含上游源码或第三方二进制。
- Steam 客户端包由 Valve CDN 下载并仅在构建/安装时校验，不提交进源码仓库；Steam、Proton 属于 Valve Corporation，本项目与 Valve 无关联。
- 工作流在定时运行和手动默认 `publish` 模式创建当前仓库 Release；`verify-only` 仅构建、签名并验证，不创建 Release 或上传产物。本地构建镜像仅本次运行使用；不创建新仓库、不修改仓库可见性、不接入外部服务，也不输出签名密钥。签名密钥由使用者自行配置和保管。
