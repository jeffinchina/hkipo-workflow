# 配置与运行

这是从实际工作流整理出的可配置版本。使用源码检出并以 `pip install -e .` 安装；技能、日历及渲染脚本按仓库目录定位。支持 macOS、Linux；常驻服务使用系统的进程管理器。

## 1. 本地配置

运行 `python scripts/configure.py`，生成 `config/*.json`、`private/config.json` 和 `private/draft-profile.json`，已有文件不会被覆盖。这些目录均不提交 Git。

- `config/service.json`：扫描频率、数据目录、技能与写作选项。默认每 60 秒扫描标题，15 分钟检查新上市汇总。
- `config/local.json`：可选 `codex_executable` 绝对路径和 `proxy_url`（仅本机回环代理）；不填则从 PATH 找 Codex 并直连。此文件不放账号密码。
- `config/publisher.json`：Word 验收、邮件与公众号私有草稿队列。
- `config/mobile.json`：IMAP 手机回复、正式通知、写作提醒和草稿更新。
- `private/config.json`：邮件服务器、邮箱应用密码及公众号 appid/appsecret。填写自己的账号；密钥不写入命令、提示词或 README。
- `private/draft-profile.json`：作者、封面永久素材 ID、配色、字号和留言开关。样例作者为空、封面为空、留言开启；真实素材须自行提供。可选 `cover_info.crop_percent_list` 传入官方图文封面裁切坐标；默认 `null`，坐标绑定同配置中的默认素材 ID。参见[交付契约](../runtime/hkipo/delivery-contracts.md#封面裁切元数据)的格式、校验与兼容边界。

所有进程启动前设置以下本机环境变量。可放入被忽略的 `.env` 后在自己的 shell 中加载；程序不会自动读取 `.env`。

```bash
export HKIPO_RECIPIENT='your-address@example.invalid' # 换成你的真实邮箱
export HKIPO_QR_PATH="$PWD/private/qr.jpg"             # 自备原始 JPEG
export HKIPO_QR_SHA256="$(python -c 'import hashlib,os; print(hashlib.sha256(open(os.environ["HKIPO_QR_PATH"],"rb").read()).hexdigest())')"
export HKIPO_PROFILE_PATH="$PWD/private/draft-profile.json"
```

缺少收件人或图片及其校验值时，投递或带页脚渲染会报错，不使用任何原作者的个人信息作为兜底。合成测试图片仅供离线测试。

## 2. 扫描与写作

先完成 README 中的只读启动，检查 `data/service/` 中的状态与健康信息。首次扫描只建基线，不自动重放历史新股。

```bash
python -m hkipo --help
python -m hkipo quota --settings config/local.json
python -m hkipo watch --config config/service.json --classify --work --enable-writer
```

写作使用既有 Codex CLI 登录；当前代码默认模型为 `gpt-6.1-sol`，需要所用 CLI/账号支持它。单篇 `write` 可用 `--model` 选择模型。额度读取失败会暂停，不绕过保护切换账号；默认不预留额度，剩余额度大于 0 时可继续；实际窗口耗尽后按真实恢复时间续做。

独立写作与审核以完整 PDF、事实底稿和冻结版本交接。审核失败后依次定点修订、重新核对正式原文，并以已证实的事实收窄表述；每轮重新独立审核，保留较好的检查点。正式证据仍有缺口时，工作进度和下一次检查时间留在本地。港交所资料更新后，相关稿件可自动重新进入审核。

服务配置 `writer_processes` 支持 1 至 3 个写作进程，未配置时为 1，示例为 2。同一发行期同一种文章的不同语种资料串行处理。正式公告与招股书在同一事务确认，已启用发现邮件的当期新股先尝试发信，再由写作进程领取。日期待核时仍发送发现通知。重启不重发已确认的邮件。标题列表滚动后最多保留 7 天的近期正式链接，取证时若同一链接的 PDF 摘要发生变化，须重新核验封面。

`writer_options.auto_peer_sources` 只对启用自动写作、且没有指定补充 PDF 的新股分析生效。候选企业必须与发行人主营业务匹配。每份招股书最多提名两轮，每轮最多两家沪深上市企业。程序从巨潮资讯、沪深交易所、中国货币网及披露易取证，按披露时间核验。候选或证据不足时可在 `supplemental_pdf_paths` 中指定补充资料。确认材料前保留待补源状态，重试时核对原始文件摘要。

同行股本以正式披露的当期数字为准。支持公告披露日的实际总股本及精确到单股的四位小数万股表述。遇到 A+H 公司，先从财报核对港股代码，巨潮缺当期月报时查披露易 FF301，核对上月末日期和两地代码。若月末后出现可能改变已发行股数的公告，不沿用旧数。候选未通过时保留待核状态，发现邮件照常处理。

写作或独立复核遇到模型繁忙，先由命令行工具自行重连。如果最后一个事件仍明确报告模型繁忙且调用失败，队列记录 `model_capacity`，释放工作名额并在五分钟后重试。输入指纹和完成校验一致时沿用已完成阶段。普通写作错误仍有重试上限，模型繁忙不等于账号额度耗尽。文章仍须通过独立复核和投递校验。

核对监控结果时先查 `health.json` 中的 `offer_coverage`。正式文件成对到齐五分钟后仍缺分类或发现邮件回执会标记异常。分类原因见 `components.classification.result.offer_attention[].details`，当天上午的格式问题重试间隔不超过十五分钟。详见[分类和通知核对规则](../runtime/hkipo/classification-contracts.md#核对发现通知)。

披露易整段查询异常时，先检查独立来源，再按香港日期分段重试。分段中可核实的公告仍可入队；原扫描水位和告警会保留到覆盖缺口补齐。

启用招股提醒时，在 `config/service.json` 填入 `offer_notice_config`（例如 `private/config.json`）和带时区的 `offer_notice_enabled_since`（启用时间），以 `watch --classify --work --enable-writer` 运行。确认正式新股及发行期后，立即独立发送发现邮件，不要求先核实开招日期，也不等待文章完成。邮件分列正式发售公告与招股书链接，写明已核实的开招日和截止登记日。日期未知或冲突时只写「发现港交所正式招股文件，招股日期待核验」、已确认的官方链接，以及文章审核后另行发送，不猜开招或截招日期。每个发行期沿用同一发现邮件去重键，日期晚补、分类格式更新或文章受阻都不会重发已确认的发现邮件。SMTP 结果不明仍先核对，不盲目重发。首次扫描基线及通知启用时间继续生效，切换前已发现的项目不会自动补发。

时间表只控制日期相关排程：核实后在开售日香港时间 07:15、08:45 各增加一次提醒（与北京时间相同），各时段独立去重。日期无法核实时暂停日期提醒排程，发现信照常发送；日期晚补后更新同一发行期记录并排定剩余时段。定时提醒仅覆盖开售当天，首次发现或日期核实前已过的时段不集中补发；已登记时段遇到发送前故障，会在下个时段前或当天结束前重试。发现邮件遇到确认尚未发送的暂时故障，按既有退避规则重试，已知日期时如属晚发会标明原开售日。

两封定时提醒在实际发送时读取当前发行期的最新写作记录，说明尚未开始、等待资料、写作/审核中、额度暂停、待排版验收或已投递等状态。通过内容审核的当前成稿会重新核验并全文放入邮件正文；正在修改或尚未通过审核的稿件不会冒充成稿。Word 排版验收及公众号私有草稿状态另行说明，不影响定时文字提醒。

## 3. Word 与手机排版验收

安装 LibreOffice 和中文字体。macOS 可使用“冬青黑体简体中文”；Linux 建议安装 Noto Sans CJK，并在 LibreOffice 中确认中文字体替代正常。`HKIPO_SOFFICE` 可指定 LibreOffice 可执行文件。

Word 从同一份内容生成 DOCX，转换为 PDF 和逐页 PNG，再由独立视觉审核检查漏字、裁切、重叠及图片。主渲染入口失效时直接调用本机 LibreOffice 再转成页面图像。有多个本地可执行文件时可尝试不同安装。渲染全不可用时预约后续重试，保留已审核原稿，不超额消耗排版审核次数。全部通过才能冻结。

手机排版工具需另行安装：

```bash
npm install
npx playwright install chromium
```

默认使用 Playwright 的 Chromium；`HKIPO_CHROME_PATH` 可指定本机 Chrome，`HKIPO_NODE` / `HKIPO_PLAYWRIGHT_MODULE` 可覆盖运行路径。几何检查使用本机 HTML，阻止外部页面资源请求。

手机邮件流程还要求 `private/approved-template.json`：由实际模板预览验收产生，包含 `template_sha256` 和 `local_visual_confirmed: true`。指纹通过 `hkipo.mobile_layout.template_fingerprint()` 计算；必须先检查真实模板及公众号草稿呈现，再记录通过。样式、图片或模板变化后需要重新验收，仓库不提供现成的“已通过”凭据。

## 4. 邮件、公众号草稿与手机回复

在私有配置的 `email.recipients` 中填写收件人数组，例如 `["reader@example.invalid", "another@example.invalid"]`。招股提醒、分析、暗盘、出签提醒和状态回执均使用该列表；原有单收件人环境变量 `HKIPO_RECIPIENT` 仍作为未配置列表时的兜底。新增收件人仅接收邮件，不自动取得手机回复的作者权限。真实邮箱只存于本机私有配置，不入库。

先保持 `enable_deliveries: false`，检查准备结果。部署验收可用 `acceptance_mode` 和明确的 `accepted_event_ids` 仅处理所选事件；不要批量重放历史记录。真实邮件与草稿链路验收后，再按需启用投递，并设置 publisher 的 `production_accepted: true`。

```bash
python -m hkipo publisher --config config/publisher.json --watch
python -m hkipo mobile-service --config config/mobile.json --watch
```

公众号只通过官方接口创建或更新私有草稿，不自动公开发表。除作者、封面和留言选项外，新股分析还将「一、基本情况」前唯一一句引言连同标点写入 `digest`。声明原创、赞赏、加入合集等接口未支持的选项直接跳过，不通过浏览器或其他方式补设，不阻断草稿或邮件，也不触发旧稿重推。

正式配发或异常公告触发通知，作者可以回复关联邮件，在手机上完成后续文字。原始回复保留本地，按已验收模板生成草稿并回执。写作提醒使用经核实的香港工作日日历。

每只新股单独保存一篇公众号私有草稿。按香港公开招股开始日分组，日期暂缺时取该发行期的招股书日期。以首次为草稿分配封面的顺序编号。每天从第 1 张开始，只有一篇也用第 1 张。第 5 篇回到第 1 张，第 6 篇用第 2 张，依此循环。同日任意连续四篇的封面不重复，相邻两篇也不重复。重试或更新同一篇时沿用首次分配的素材和两个裁切框，不多占一个位置。作者在手机的公众号助手按需合并，逐篇确认原创，自行预览和发表。

在 `config/publisher.json` 中设置 `offer_cover_rotation` 时，依次填入四个对象，每个对象包含不同的永久素材 `thumb_media_id` 及对应的 `cover_info`。每项均须指定 `2.35_1` 和 `1_1`，格式见[封面裁切元数据](../runtime/hkipo/delivery-contracts.md#封面裁切元数据)。务必对照实际原图检查两个框，四张素材应有明显差异。该配置优先于旧的 `offer_cover_paths`。省略或设为 `null` 时保留旧的本地备选图机制。未设置轮换前已分配的草稿保留原封面。素材与坐标只在私有配置中保存，不影响暗盘稿件或分析邮件。

邮件连接、登录或公众号令牌获取遇到故障时，已确认尚未发送的渠道会自动退避重试。SMTP/接口写入后超时可能已经送达，回执不确定的渠道进入待核对队列。已确认的渠道保留回执，另一渠道恢复时无需重发。健康信息、投递回执和下次重试时间仅留本地。

启用并验收外发的 publisher 使用 `ip_check_interval_seconds: 18000`，每5小时主动检查微信取令牌接口；正常巡检和受阻后的定时复测使用同一周期。`poll_seconds: 60` 仅是工作队列轮询，不代表每分钟访问微信。已知IP阻断的草稿不会通过旧投递退避提前重复取令牌；真实推稿首次报错和用户确认更新属于即时事件。

只有微信40164返回的有效IP与该账号持久记录的IP不同，才单独邮件提醒追加接口白名单。IP相同、IP无法核验、其它接口错误和正常巡检均不发送IP变化邮件，只记录健康状态。同一个尚未处理的IP不会重复提醒，即使返回的IP组合或进程重启也不会重复。基线优先来自用户确认且接口恢复过的历史记录；全新账号没有已知基线时，首次观察仅建基线，不冒称IP已经变化。token成功不代表取得了调用方当前IP，也不用于虚构IP基线。未知提醒发送结果进入待核对，不盲目重发。

用户确认“已添加”可通过 `WeChatIPWatch.confirm_updated()` 记录并立即请求复测，不等5小时；这条确认本身不能标记访问已恢复。只有真实取令牌成功才记录访问恢复，并立即唤醒对应草稿，越过原先的投递退避时间；已确认发送的文章邮件仍按账本去重。后台未提供白名单读回能力，因此成功记录表示接口访问恢复，不宣称已读回或代为修改了白名单。恢复记录持久保存，进程重启后会补同步尚未完成的关联草稿。

本地SQLite的 `wechat_ip_watch`、`wechat_ip_watch_health` 和关联表保存账号摘要、受阻IP、发现/提醒/用户确认/验证恢复时间及关联研究任务；publisher健康文件回显进程PID、实际IP检查周期、队列周期及 `ip_whitelist` 探测结果。修改周期并重载时，应把旧健康计时迁为最近实际探测时间加18000秒；尚未验证的用户确认请求保留即时复测。核对launchd实际PID/配置路径、健康文件PID与周期、数据库last/next时差，不能只查看源码默认值。关闭 `enable_deliveries` 或未通过生产/指定事件验收时，不发送提醒或调用接口。真实IP、邮箱、令牌和运行账本均不纳入公开仓库。

## 5. 常驻运行与维护

四个入口分别承担发现与写作、Word 与投递、手机回复、暗盘收盘提醒。应由进程管理器分别托管，避免写作阻塞扫描。macOS 可运行 `python scripts/make_launch_agents.py` 生成本机 plist，输出在被忽略的 `data/deployment/`；该命令不安装或启动服务。生成时 `--enable-writer` 才允许常驻写作，投递仍由配置中的开关决定。

生产启用投递后，可把扫描配置的 `publisher_health_path` 设为投递服务的 `health.json` 路径。扫描端只读该文件，成功时间缺失、超过 10 分钟未成功或投递进程请求重启时，本地健康状态会标记异常。长时间版面验收也可能暂时超过阈值。投递服务连续三轮遇到进程异常、无法获取锁或 IP 监控内部异常时退出，由启用了 KeepAlive 的进程管理器重新启动。队列恢复和等待白名单期间沿用持久化的 IP 检查时间。

检查扫描健康文件中的 `alerts`、`components.classification.result.offer_attention`、`queue_attention` 和 `queue_recovery`，以及投递健康文件中的 `last_success_at`、`failure_reason` 和 `last.attention`。邮件和草稿分别核对投递账本。电脑睡眠或用户会话未启动期间无法实时扫描，唤醒后应检查上次成功时间、补扫范围及已过期提醒。发现通知只覆盖最近 7 天的正式发行期。离线百股测试使用模拟服务，实际可用性仍取决于正式资料、账号额度和外部接口。

日历在 `runtime/data/hk-calendar/` 中按年份保存公开来源及核验记录；缺少已核实年份会暂停提醒，不能猜下一工作日。更新年份时按该目录的 `SOURCES.md` 复核。

维护检查：

```bash
python scripts/run_tests.py
python scripts/privacy_scan.py
python scripts/privacy_scan.py --staged
```

仓库另附 `examples/github-actions-tests.example.yml`，具备 GitHub Actions 工作流写入权限后，可移至 `.github/workflows/tests.yml` 启用远端检查。当前发布授权不包含该权限，默认执行本地检查及提交前隐私扫描。

回归测试使用合成图片和模拟模型、邮件、接口。13 个历史原文回放测试因不附带私人研究目录而默认跳过；其余测试离线运行。发布前另查暂存内容，不能只靠忽略规则或自动扫描判断所有内容都适宜公开。


## 暗盘收盘点评

运行配置生成器后，填写 `config/grey.json`，确认 `reply_db` 指向手机回复入口使用的同一账本。首次默认禁用；按所用账号完成邮件验收后将 `enabled` 设为 `true`，然后运行：

```bash
python -m hkipo grey-service --config config/grey.json --watch
```

此进程独立于 IMAP 和 PDF/模型工作：只在暗盘收盘后有界采集，通常从18:30:30后开始，固定18:40将同一股票的辉立和富途分别写入一封邮件；半日市仍在18:40提醒。正式配发未公布、核验未完成或某一平台数据缺失都会明确显示，不延期邮件、不拼接两平台高低价。晚到配发继续独立核验入库，不重复当天提醒。

富途使用致富证券官方页面明确标注的富途数据；辉立采用辉立官方日行情，并与 AAStocks 官方页面标注的辉立分时交叉核验。辉立分时为5分钟图表采样，富途为分钟数据，均不伪装成完整逐笔。真实开盘与图表参考锚分开；行情只保留当日，必须当日收盘后取回并本地落档。具体字段及文风见[暗盘点评规范](grey-analysis.md)。

`service.json` 的 `grey_state_db` 允许为当前/未来暗盘证券核实启动时已有的正式招股文件，只建立IPO发行期关联，不重发历史申购文章。正式配发保留原始类型，worker在完整来源与独立复核后产出资料底稿，投递端不把它自动发布成长篇文章。


### QQ 邮件回复关联

部分 IMAP 服务会改写送达邮件的 Message-ID，并对中文主题、BEFORE 或 Message-ID 搜索返回空结果。工作流先按已登记提醒查询；必要时仅在同一账号的已发送邮件中查找有界候选，读取服务器 INTERNALDATE 进一步限制时间范围，再逐项核对精确邮件头、完整正文及附件，建立稳定标识映射。作者回复仍须有同账号已发送副本且正文、附件、关联线程完全一致；不会仅凭发件人或相同主题认定本人回复。

系统发出的已登记提醒和状态回执不会被再次当作作者正文。身份核验后，原始作者文字留档并进入既有排版、私有草稿及回执流程。

### 暗盘手机稿的接收与反馈

在私有 `config/mobile.json` 的 `grey_covers` 中分别配置 `surprise`（惊讶）和 `tears`（流泪）。各自使用不同的 `thumb_media_id` 和对应的 `cover_info.crop_percent_list`，必须同时配置 `2.35_1` 与 `1_1` 两个裁切框，坐标格式见[封面裁切元数据](../runtime/hkipo/delivery-contracts.md#封面裁切元数据)。不使用新股默认素材或邮件图片作为暗盘封面。命令行单独处理暗盘稿时将同一 `grey_covers` 放在命令读取的私有配置中。未配置时可以预览，无法投递暗盘草稿。真实素材编号只放在私有配置中。

直接回复暗盘提醒或同篇的成功回执即可。简化格式和张数校验见[暗盘规范](grey-analysis.md)。启动服务前需核对新版手机预览和模板指纹，作者配图的替代文本已按文章类别区分。启用投递且退出验收模式后，手机服务默认对新收到并核实的暗盘回复开启处理失败提示。可在手机服务配置中设 `notify_grey_failures` 为 `false` 关闭。问题提示默认只发本人。需要与其他提醒共用收件名单时，在手机服务配置中将 `grey_issues_use_recipients` 设为 `true`，收件人将取自 `email.recipients`。此设置不改变作者回复权限。问题提示独立于成功回执和 IP 提醒，不据历史回复补发，不处理未经本人身份验证的邮件。不能确定发送结果时先核对投递记录。
