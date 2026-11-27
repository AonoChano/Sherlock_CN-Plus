# 国内平台目标清单

本文件记录 `sherlock_project/resources/data.cn.json` 中每个目标的判定方式、验证结果，以及暂时无法支持的主流平台及原因。

验证时间：2026-11-27，实测网络为国内直连。平台风控会变化，遇到结果异常时请先按下文「复验」重新跑一遍。

## 已支持

| 平台 | 查询标识 | 探测端点 | 判定依据 | 已验证账号 |
| - | - | - | - | - |
| 抖音 | 抖音号 `unique_id` | `iesdouyin.com/web/api/v2/user/info/?unique_id=` | 返回 `status_code` 为 5 时视为不存在 | `douyin` |
| 知乎 | 主页 slug | `zhihu.com/api/v4/members/{slug}` | 200 存在，500 不存在 | `zhouyuan` |
| 豆瓣 | 豆瓣 ID | `douban.com/people/{id}/` | 404 不存在 | `ahbei` |
| 哔哩哔哩 | 数字 UID | `api.bilibili.com/x/web-interface/card?mid=` | 返回 `code` 为 -404 / -400 时视为不存在 | `2` |
| 网易云音乐 | 数字 UID | `music.163.com/api/v1/user/detail/` | 返回 `code` 为 404 时视为不存在 | `1` |
| NGA | 论坛用户名 | `bbs.nga.cn/nuke.php?func=ucp&username=&__output=11` | 返回体含 `"error":[` 时视为不存在 | `nga` |
| AcFun | 数字 UID | `acfun.cn/u/{uid}` | 404 不存在 | `1` |
| 洛谷 | 数字 UID | `luogu.com.cn/user/{uid}` | 404 不存在 | `1` |
| 博客园 | 博客用户名 | `cnblogs.com/{user}/` | 404 不存在 | `dudu` |

几点说明：

- 哔哩哔哩、网易云音乐、AcFun、洛谷的「用户名」其实是站内数字 ID，输入昵称不会命中。这是平台本身的 URL 结构决定的。
- 抖音只接受抖音号。主页地址里的 `sec_uid` 无法从抖音号直接拼出来，所以命中后会用接口返回的 `sec_uid` 生成主页链接（`urlFromResponse`）。
- 知乎网页端对非浏览器请求返回 403，因此走 `api/v4/members`。该接口用 500 表示用户不存在，属于平台行为，不是请求失败。
- 豆瓣、知乎在请求密集时可能返回 403 或 429。这种情况会被记为 Unknown，不会算作「已注册」。

## 暂不支持

| 平台 | 原因 | 实测表现 |
| - | - | - |
| 小红书 | 网页端是纯前端渲染，用户数据接口需要 `x-s` / `x-t` 签名，且未登录时主页只返回页面壳 | 真实 ID 与随机 ID 都返回 200，字节数完全一致；`api/sns/web/v1/user/otherinfo` 返回 406 |
| 快手 | 主页为前端渲染，接口需要 Cookie 与签名 | 真实 ID 与随机 ID 都是 200，页面大小相差不到 100 字节 |
| 微博 | 未登录请求被跳转到访客系统，`ajax/profile/info` 返回 403 | 所有请求落到 `passport.weibo.com/visitor/visitor` |
| 百度贴吧 | 触发百度安全验证 | 任意用户名都返回 403「百度安全验证」 |
| 淘宝 / 闲鱼 / 得物 | 必须登录，页面无服务端渲染的用户信息 | 真实与随机 ID 返回同一份页面壳 |

如果后续要覆盖这些平台，可行的方向只有两种：

1. 由使用者提供自己账号的 Cookie，再读取登录态下的页面数据。需要新增 Cookie 注入能力，并且要接受 Cookie 过期、账号被风控的问题。
2. 引入浏览器内核渲染页面。依赖体积大，且小红书、抖音仍可能要求登录。

两种方式都超出了「无凭证、纯 HTTP」的范围，所以这一版没有实现。

## 复验

`devel/cn_probe.py` 会读取 `data.cn.json`，对每个目标分别请求已验证账号和一个随机串，打印状态码、响应大小和命中情况：

```console
python devel/cn_probe.py
python devel/cn_probe.py 抖音
```

新增目标时，先在 `data.cn.json` 里写好条目并打上 `tags: ["cn"]`，再用这个脚本确认「已验证账号 = 命中、随机串 = 不命中」，最后跑一次完整检查：

```console
python -m sherlock_project --cn --print-all <已验证账号>
python -m sherlock_project --cn --print-all <随机串>
```

## 使用边界

这些检查只读取公开页面和公开接口，不登录、不绕过验证码。请控制请求频率，不要用于骚扰、人肉或批量收集他人信息。
