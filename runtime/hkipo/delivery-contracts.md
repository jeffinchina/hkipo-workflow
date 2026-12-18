# 交付模块契约

`Deliverer(store, config_path=显式私有JSON路径)`；测试可传`config=内存字典,smtp_sender=fake,wechat_client=fake`。不隐式读原配置、不读.wx_token.json、不写token缓存。实际发送为调用者的显式操作，无import副作用。

- `email(release,recipient=None)`：同bundle文章纯文本+HTML正文，强制article.docx附件。默认读取私有配置 `email.recipients` 收件人数组，未配置时使用 `HKIPO_RECIPIENT`；显式 recipient 可覆盖。配置email含smtp_host/smtp_port/user/password。提醒、分析、手机回执和暗盘邮件共用收件人列表；接收邮件不授予作者回复权限。
- `draft(release,thumb_media_id=None,cover_path=None,cover_authorized=False,update_existing=False)`：只草稿，配置wechat含appid/appsecret。必须显式封面永久素材ID，或经授权本地cover；否则needs_cover、完全不请求API。正文现由render产生纯文字HTML，无自动旧图。已有同event/account confirmed草稿且新payload不同，必须update_existing=True才能draft/update原media_id；未开启时返回update_requires_explicit_request。
- 返回status：confirmed / already_confirmed / needs_reconciliation / needs_cover / update_requires_explicit_request。预检失败抛仅含安全码的DeliveryError。format_ui_verified永远False，API回执不能证明平台最终排版。

release是dict或JSON路径，必须含event_id/bundle_path/review_path/quality_path/output_dir/files_sha256/sourcesmanifest_path/bundle_sha256/review_sha256/visual_qa_path。sourcesmanifest_path是prepare_documents生成的完整PDF manifest；files_sha256为output_dir下basename->SHA256，必须包含article.txt、article.html、article.docx。visual_qa JSON必须confirmed:true及docx_sha256等于冻结Word。

发送前重读bundle/review与全部输出hash，重跑validate_bundle(真实PDF/hash/引用及独立review)，要求存量quality和实时quality均pass；文章txt/html必须等于由bundle重渲染的正文，禁止将完成通知冒充文章。数据读取后被冻结在内存再发，避免读后文件改动影响本次payload。

key=event/channel/recipient-or-account/payload的SHA256；payload包括标题、正文、邮件Word hash或草稿封面hash/ID。原子BEGIN IMMEDIATE在账本写unknown前还检查同event/channel任何未决unknown，防通过更换正文绕过。任何transport后错误均保留unknown，不自动重试；先对账再由人决定恢复。成功收据只记Message-ID或media_id、payload/account hash。SMTP服务接受不等于收件人最终收取，成功后落盘前崩溃仍可能不确定，不承诺exactly-once。

官方文档于2026-11-19只读curl核验（旧offiaccount路径404，新service路径有效）：

- https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html ：draft/add、永久封面素材、正文限制。
- https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html ：media_id/index/articles object，返回errcode。
- https://developers.weixin.qq.com/doc/service/api/base/api_getaccesstoken.html ：GET token及appid/secret/grant_type，内存使用。
- https://developers.weixin.qq.com/doc/service/api/material/permanent/api_addmaterial.html ：永久图片素材media_id。
- https://developers.weixin.qq.com/doc/service/api/material/permanent/api_uploadimage.html ：media/uploadimg，正文图片URL；仅PNG/JPG且<1MB。

WeChatClient允许以上5种API路径，显式拒绝其他接口（含发布）；禁重定向和写入重试。transport可注入requester(method,url,body,headers)->dict。异常不会回显带access_token的URL。12项纯fake测试通过，未读取真实私有配置，未发邮件/请求账号API/创建草稿。

草稿版本回退A→B→A按当前最新confirmed payload判断；显式更新仍draft/update同media_id，不会被历史A投递key误当成已是当前内容。

## 新股分析草稿摘要

仅对 `kind=offer` 的新股分析，由投递程序从已校验的冻结稿中取得「一、基本情况」之前唯一的单行 `hook`。新增和更新私有图文草稿时，均将原句和标点写入 `digest`，并计入投递指纹。正文和邮件保持原样。缺失或不合规的引言在写作时退修，投递前复查，不以微信自动截取的正文代替。已按旧规则确认的相同稿件继续沿用原回执。

只调用官方接口。当前[新增草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html)和[更新草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html)均未列出声明原创、赞赏或加入合集的设置字段，直接跳过这些设置。不通过浏览器或其他方式补设，不产生待办、提醒或额外重试。

## 封面裁切元数据

2026-12-08只读核验当前微信官方[新增草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html)及[更新草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html)文档：`news` 图文支持 `cover_info.crop_percent_list`，比例为 `2.35_1` 与 `1_1`。左上角为 `(0,0)`、右下角为 `(1,1)`，每项使用字符串 `ratio/x1/y1/x2/y2`。当前文档没有旧式 `pic_crop_235_1/pic_crop_1_1` 顶层参数；实现采用当前正式结构。裁切只随草稿传递坐标，不改写、缩放或裁剪原图文件。

私有草稿样式配置可选 `cover_info`；缺省或 `null` 时完全省略API裁切字段，原有payload指纹不变。以下示例对应一张假设的2000×1000原图，真实坐标必须按实际上传原图尺寸和构图重新确定：

```json
{
  "cover_info": {
    "crop_percent_list": [
      {"ratio":"2.35_1","x1":"0","y1":"0.074468","x2":"1","y2":"0.925532"},
      {"ratio":"1_1","x1":"0.25","y1":"0","x2":"0.75","y2":"1"}
    ]
  }
}
```

程序校验已知字段、最多两个不同的图文比例、0至1范围、最多六位小数及矩形正宽高，统一坐标及比例顺序后生成指纹；未知比例、重复项、倒置或越界坐标在请求token前拒绝。归一化矩形的像素宽高比取决于原图尺寸，只有永久素材ID时本地无法验证该尺寸，须在选框时核对，最终由微信接口检查。

默认裁切绑定样式配置中的 `thumb_media_id`。publisher和手机入口都使用同一 `draft_metadata` 校验器，并传入本次选用的素材ID；备选封面与新上传文件不会继承另一张默认封面的坐标。`Deliverer.draft(...,cover_info=...)` 与手机 `process(...,cover_info=...)` 可显式指定本次坐标；显式空对象可省略默认坐标。手机若使用本地默认封面上传，须显式给出对应裁切或改用与样式一致的永久素材ID。

有裁切时，草稿新增/更新的API请求和publisher的payload指纹包含完整 `cover_info`；手机裁切草稿回执额外保存实际请求payload摘要。历史release格式及渲染样式不变，未配置裁切的旧去重键不变，已完成的手机回复不会因默认裁切变化而重新创建或更新。更改默认只影响后续有授权的投递调用，不自动重放旧稿。API接受坐标不等于客户端显示已验收，仍保留 `ui_verified=false`。
