/**
 * 个人中心。
 *
 * 用到的接口：
 *   GET  /user/info         用户信息
 *   POST /order/statusCount 各状态订单数（做徽标）
 *   POST /logout            退出（清 Sa-Token 会话）
 */

import { api, auth, pic } from "../api.js";
import { clearUser, refreshCartCount } from "../store.js";
import { $, confirmBox, esc, maskMobile, navBar, toast } from "../ui.js";

const CHEV = `<svg class="chev" viewBox="0 0 24 24" fill="none" stroke-linecap="round" stroke-linejoin="round" stroke-width="2"><path d="M9 5l7 7-7 7"/></svg>`;

/**
 * 「电商问数」入口的白名单（手机号）。
 *
 * ## 为什么是白名单，而不是"判断是不是管理员"
 * 这个商城的 H5 侧**没有"管理员"这个角色**。`shop_member` 表里只有一个 `user_level`
 * （0 普通 / 1 VIP / 2 高级VIP）——那是**客户等级**，不是管理权限。
 * 真正的管理员在**另一套系统**里：`sys_user` + Spring Security + JWT，跑在端口 81，
 * 和 H5 的 Sa-Token 是两套完全独立的认证。所以"H5 登录后按角色显示"这条路不存在。
 *
 * ## ⚠️ 必须认清：前端隐藏入口**不是安全措施**
 * 任何人知道地址都能直接打开 `http://localhost:8400`——改个 localStorage 或手输 URL 就绕过了。
 * **真正的防线是问数服务自己的访问令牌闸门（`ASK_ACCESS_TOKEN`）**。
 * 这个白名单只解决"别让普通用户在菜单里看到它"，属于**体验**，不属于**鉴权**。
 * 代码注释里写清楚这一点，是为了避免以后有人把它当成权限控制。
 */
const ASK_WHITELIST = ["13800000001"];

// 问数服务是**独立进程、独立端口**（见 waynboot-ask/README.md），所以这里是绝对地址。
// 部署到别的机器上要改成对应域名——这是当前唯一的硬编码点。
const ASK_URL = "http://localhost:8400";

export default async function profilePage(root) {
  navBar({ title: "我的", sub: false });

  const cached = auth.user;
  root.innerHTML = `
    <div class="profile-head">
      <img src="${esc(pic(cached?.avatar))}" alt="">
      <div>
        <div class="who">${esc(cached?.nickname || "加载中…")}</div>
        <div class="sub">${esc(maskMobile(cached?.mobile || auth.mobile))}</div>
      </div>
    </div>

    <div class="card">
      <div class="cell" id="allOrders">
        <div class="cell-label">我的订单</div>
        <div class="cell-value">全部订单</div>${CHEV}
      </div>
      <div class="stat-row" id="statRow">
        ${["待付款", "待发货", "待收货", "待评价"].map((n) => `<div class="stat" data-type=""><b>-</b><span>${n}</span></div>`).join("")}
      </div>
    </div>

    <div class="card">
      <div class="cell" data-href="#/profile/edit"><div class="cell-label">编辑资料 / 改密码</div>${CHEV}</div>
      <div class="cell" data-href="#/address"><div class="cell-label">收货地址</div>${CHEV}</div>
      <div class="cell" data-href="#/coupons"><div class="cell-label">我的优惠券</div>${CHEV}</div>
      <div class="cell" data-href="/chat" data-external="1"><div class="cell-label">AI 客服对话</div>${CHEV}</div>
      ${
        ASK_WHITELIST.includes(auth.mobile)
          ? `<div class="cell" data-href="${ASK_URL}" data-external="1">
               <div class="cell-label">电商问数 <span class="only-me">仅内部</span></div>${CHEV}
             </div>`
          : ""
      }
    </div>

    <div class="card">
      <div class="cell" style="cursor:default">
        <div class="cell-label">商城版本</div><div class="cell-value">wayn 1.3.0</div>
      </div>
    </div>

    <div style="padding:18px 12px">
      <button class="btn block danger" id="logout">退出登录</button>
    </div>`;

  // 订单状态入口：数字来自 statusCount，点是跳订单列表对应 tab
  api("/order/statusCount", { method: "POST" })
    .then((counts) => {
      const map = [["unpaid", 1], ["unship", 2], ["unrecv", 3], ["uncomment", 4]];
      $("#statRow", root).innerHTML = map
        .map(
          ([key, type], i) =>
            `<div class="stat" data-type="${type}"><b>${counts?.[key] ?? 0}</b><span>${["待付款", "待发货", "待收货", "待评价"][i]}</span></div>`,
        )
        .join("");
      bindStats();
    })
    .catch(() => bindStats());

  function bindStats() {
    $("#statRow", root)
      .querySelectorAll(".stat")
      .forEach((el) => (el.onclick = () => (location.hash = `#/orders?showType=${el.dataset.type}`)));
  }

  $("#allOrders", root).onclick = () => (location.hash = "#/orders?showType=0");
  root.querySelectorAll("[data-href]").forEach((el) => {
    el.onclick = () => {
      const href = el.dataset.href;
      // 客服页是独立 HTML，用整页跳转（它不在这个单页路由里）
      if (el.dataset.external) location.href = href;
      else location.hash = href;
    };
  });

  $("#logout", root).onclick = async () => {
    if (!(await confirmBox({ title: "退出登录？", okText: "退出" }))) return;
    try {
      await api("/logout", { method: "POST" });
    } catch {
      /* 服务端退出失败也要清本地，否则用户会被卡在登录态 */
    }
    auth.clear();
    clearUser();
    await refreshCartCount();
    toast("已退出登录");
    location.hash = "#/login";
  };

  // 拉最新的用户信息（失败就用缓存里的）
  try {
    const info = await api("/user/info");
    auth.saveUser(info);
    const head = $(".profile-head", root);
    head.querySelector(".who").textContent = info.nickname || "未设置昵称";
    head.querySelector(".sub").textContent = maskMobile(info.mobile);
    if (info.avatar) head.querySelector("img").src = pic(info.avatar);
  } catch {
    /* 保持缓存展示 */
  }
}
