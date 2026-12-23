(function () {
  "use strict";

  var labels = {
    queued: "排队中", active: "处理中", blocked: "受阻", verification: "待验证",
    unknown: "状态未知", ineligible: "不符合条件", duplicate: "重复",
    accepted: "已接收", pending: "待审核", scheduled: "已排期", published: "已发布",
    email_sent: "邮件已发送", reported: "用户已报告", skipped: "已跳过", retry: "延后只读复查"
  };
  var attentionStates = ["blocked", "verification", "unknown", "retry"];
  var sourceStates = {
    "form in progress": "处理中", "submitted": "站方已收件", "awaiting approval": "待审核",
    "published": "记录称已发布", "submitted — user reported": "用户已报告",
    "blocked — manual verification": "待人工验证",
    "submission outcome unknown": "结果未知", "email send outcome unknown": "邮件结果未知",
    "email sent — awaiting reply": "邮件已发送", "duplicate — no action": "已有条目",
    "ineligible": "不符合条件", "unavailable": "受阻", "paid-only": "不符合条件",
    "terminated by user": "已跳过", "draft saved": "受阻"
  };
  var stateOrder = Object.keys(labels);
  var view = {
    data: null, matrixMode: "status", matrixPage: 0, matrixQuery: "",
    domain: "", brand: "", status: "", query: "", quick: "all", page: 0,
    attention: [], verificationPage: 0, controlAssistPage: 0, detailKey: null, detailTrigger: null, busy: false, fetching: false,
    lastSignature: "", error: "", exporting: false, snapshot: typeof window.SPD_SNAPSHOT !== "undefined" && window.SPD_SNAPSHOT !== null
  };
  var MATRIX_SIZE = 6;
  var JOB_SIZE = 12;
  var VERIFICATION_SIZE = 8;
  var CONTROL_ASSIST_SIZE = 6;
  var $ = function (id) { return document.getElementById(id); };
  var arr = function (x) { return Array.isArray(x) ? x : []; };
  var num = function (x) { return typeof x === "number" && Number.isFinite(x) ? x : null; };
  var fmt = function (n) {
    return num(n) === null ? "—" : new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2}).format(n);
  };
  function value(x) {
    if (x === null || x === undefined || x === "") return "—";
    if (typeof x === "object") {
      try { return JSON.stringify(x, null, 2); } catch (_) { return "—"; }
    }
    return String(x);
  }
  function esc(x) {
    return String(x === null || x === undefined ? "" : x).replace(/[&<>"']/g, function (c) {
      return {"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c];
    });
  }
  function currentGuidance(x) {
    if (typeof x !== "string") return x;
    if (/^\s*验证码\s*自动调用\s*Skydive(?:\s*[（(]\s*SC\s*[)）])?\s*[。！!，,]?\s*$/i.test(x)) return "验证码单独交接";
    return x.replace(/已有需用户处理的事项，其它站继续。收尾时按品牌汇总。/g,
      "本批有事项待核实，其它站继续。收尾时按品牌汇总。")
      .replace(/人工验证由用户完成。|验证仍交给用户。/g, "验证结果待站方确认。")
      .replace(/本机未找到 Agent Verify，保留原页交给用户。/g, "本机未找到 Agent Verify，保留原页记录。")
      .replace(/宿主无法核对验证提示，保留原页交给用户。/g, "宿主无法核对验证提示，保留原页记录。");
  }
  function icon(name) {
    return '<svg class="icon" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
  }
  function dateText(raw, short) {
    if (!raw) return "—";
    var d = new Date(raw);
    if (Number.isNaN(d.getTime())) return value(raw);
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", year: short ? undefined : "numeric", month: "2-digit",
      day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    }).format(d);
  }
  function safeURL(raw) {
    if (typeof raw !== "string") return null;
    try {
      var u = new URL(raw);
      return (u.protocol === "https:" || u.protocol === "http:") ? u.href : null;
    } catch (_) { return null; }
  }
  function linkValue(raw) {
    var url = safeURL(raw);
    return url ? '<a href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">' + esc(raw) + '</a>' : esc(value(raw));
  }
  function uniq(items) {
    return Array.from(new Set(items.filter(function (x) { return x !== null && x !== undefined && x !== ""; }).map(String)));
  }
  function sorted(items) {
    return items.slice().sort(function (a, b) { return String(a).localeCompare(String(b), "zh-CN"); });
  }
  function statusLabel(s) { return labels[s] || value(s); }
  function statusBadge(s) {
    var tone = ["accepted", "published", "email_sent"].indexOf(s) >= 0 ? "good" :
      ["blocked", "unknown"].indexOf(s) >= 0 ? "bad" :
      ["verification", "pending", "scheduled", "retry"].indexOf(s) >= 0 ? "warn" : "";
    return '<span class="status ' + tone + '"><i class="status-dot"></i>' + esc(statusLabel(s)) + '</span>';
  }
  function jobs() { return arr(view.data && view.data.jobs); }
  function brands() {
    return uniq(arr(view.data && view.data.batch && view.data.batch.brands).concat(jobs().map(function (j) { return j.brand; })));
  }
  function domains() { return sorted(uniq(jobs().map(function (j) { return j.domain; }))); }
  function countWhere(test) { return jobs().filter(test).length; }
  function isAttention(j) { return attentionStates.indexOf(j.status) >= 0; }
  function hasReceipt(j) { return j.status !== "reported" && j.native_receipt === true && !!j.evidence; }
  function receiptText(j) {
    if (j.status === "reported") return '<span class="muted">用户报告</span>';
    if (hasReceipt(j)) return '<span class="verified-text">站方有回执</span>';
    if (j.native_receipt === true) return '<span class="status warn">回执详情缺失</span>';
    if (j.status === "email_sent") return '<span class="muted">发送记录</span>';
    return '<span class="muted">未见站方回执</span>';
  }
  function publicText(j) {
    if (j.check_state === "unreachable") return '<span class="status warn">本次访问失败</span>';
    if (realLink(j)) return '<span class="verified-text">已核验</span>';
    if (j.verified) return '<span class="status warn">证据不完整</span>';
    if (j.public_url) return '<span class="status warn">待核验</span>';
    return '<span class="muted">未提供</span>';
  }
  function setError(message) {
    view.error = message || "";
    $("error-banner").textContent = view.error;
    $("error-banner").hidden = !view.error;
  }
  function connection(ok) {
    $("connection").classList.toggle("offline", !ok);
    $("connection").querySelector("span").textContent = ok ? "本机已连接" : "连接中断";
  }
  function dateOnly(raw) {
    if (!raw) return "尚未排期";
    var m = String(raw).match(/^(\d{4})-(\d{2})-(\d{2})/);
    return m ? m[1] + "年" + Number(m[2]) + "月" + Number(m[3]) + "日" : dateText(raw, false);
  }
  function firstRound(j) { return Number(j.round) === 1; }
  function roundDone(j) {
    if (view.data && view.data.round_metrics &&
        (j.status === "retry" || ["ready","running"].indexOf(j.closing_state) >= 0 ||
         (j.visual || {}).stage === "desktop_verification")) return false;
    return !!j.status && j.status !== "queued" && j.status !== "active";
  }
  function realLink(j) {
    var page = safeURL(j.public_url), target = safeURL(j.target), outbound = safeURL(j.outbound);
    if (!j.verified || !page || !target || !outbound || !j.domain) return false;
    var p = new URL(page), a = new URL(target), b = new URL(outbound);
    var domain = String(j.domain).toLowerCase().replace(/^www\./, "");
    var host = p.hostname.toLowerCase().replace(/^www\./, "");
    if (!p.pathname.replace(/\//g, "") || (host !== domain && !host.endsWith("." + domain))) return false;
    return a.hostname.replace(/^www\./, "") === b.hostname.replace(/^www\./, "") &&
      a.pathname.replace(/\/+$/, "") === b.pathname.replace(/\/+$/, "") &&
      Array.from(a.searchParams).every(function (pair) { return b.searchParams.getAll(pair[0]).indexOf(pair[1]) >= 0; });
  }
  function actionCount(j, key) { return (num(j[key]) || 0) > 0; }
  function roundsData() {
    var m = (view.data && view.data.round_metrics) || {};
    return arr(m.rounds).filter(function (r) {
      return r && (r.round === 1 || r.round === 2) && r.ordinary && r.closing;
    });
  }
  function renderRounds() {
    var rows = roundsData(), m = view.data.round_metrics || {};
    function rate(n) {return num(n) === null ? "—" : fmt(n) + "%";}
    $("flow-track").hidden = rows.length > 0;
    $("round-progress").hidden = !rows.length;
    $("stage-accounting").hidden = !rows.length;
    $("round-progress").innerHTML = rows.map(function (r) {
      var a = r.ordinary, b = r.closing, current = r.round === m.current_round;
      var state = r.reviewed_at ? "done" : current ? m.current_stage : "setup";
      var title = r.round === 1 ? "首轮筛选" : "二轮复用";
      var stage = {done:"已验收",review:"验收中",closing:"收尾中",ordinary:"常规投递中",setup:"未开始"}[state] || "待核对";
      function cell(name, label, stats, line, extra) {
        var active = state === name;
        var detail = stats.total ? fmt(stats.done) + " / " + fmt(stats.total) + " 项" :
          (r.reviewed_at || (current && state === "review") ? "无需执行" : "尚无任务");
        return '<div class="round-stage' + (active ? ' is-current' : '') + '"' + (active ? ' aria-current="step"' : '') +
          '><strong>' + label + '<em>' + detail + '</em></strong><small>' + (stats.total ? line : "—") +
          '</small><small>' + (stats.total ? extra : "—") + '</small></div>';
      }
      var ordinary = cell("ordinary", "常规投递", a,
        "收件 " + fmt(a.receipts) + " · 受阻或待核 " + fmt(a.unresolved) + " · 转收尾 " + fmt(a.escalated),
        "AV 参与 " + fmt(a.av) + " · 实际操作 " + fmt(a.av_actions) + " · 确认通过 " + fmt(a.av_passed));
      var closing = cell("closing", "集中收尾", b,
        "新增收件 " + fmt(b.receipts) + " · 未解决 " + fmt(b.unresolved) + " · 匹配请求 " + fmt(b.requests),
        "SC 接单 " + fmt(b.sc) + " · Computer Use 接单 " + fmt(b.cu));
      return '<div class="round-line"><div class="round-caption"><strong>' + title + '</strong><span>' + esc(stage) +
        '</span></div>' + ordinary + closing + '<div class="round-review-cell"><strong>' +
        (r.reviewed_at ? "验收可复用 " + fmt(r.reusable) + " 项" : "本轮待验收") + '</strong><small>' +
        (r.reviewed_at ? esc(dateText(r.reviewed_at, true)) : (r.round === 1 ? "验收后再分配二轮" : "验收后才能归档")) +
        '</small><small>整轮用时 ' + duration(r.span_seconds) + '</small></div></div>';
    }).join("") + (rows.length ? '<p class="panel-note">每轮先常规投递，再处理本轮遗留站点。Agent Verify（AV）负责验证指导，Skydive（SC）优先负责桌面收尾。常规任务数已包含转收尾的站点。</p>' : "");
    function elapsed(n) { return num(n) === null ? "—" : duration(n); }
    $("effect-rows").innerHTML = rows.map(function (r) {
      var a = r.ordinary, b = r.closing;
      function measure(n, d, p) {
        return '<td>' + (num(p) === null ? "—" : '<strong>' + rate(p) + '</strong> · ' + fmt(n) + " / " + fmt(d)) + '</td>';
      }
      return "<tr><td>" + (r.round===1 ? "首轮" : "二轮") + "</td>" +
        measure(a.independent,a.done,a.independent_rate) + measure(a.av_confirmed,a.av_completed_attempts,a.av_rate) +
        measure(b.receipts,b.done,b.receipt_rate) + measure(b.sc_receipts,b.sc_completed,b.sc_rate) + "</tr>";
    }).join("");
    $("stage-rows").innerHTML = rows.map(function (r) {
      return ["ordinary","closing"].map(function (k) {
        var item = r[k];
        var cells = [r.round === 1 ? "首轮" : "二轮", k === "ordinary" ? "常规" : "收尾", fmt(item.total),
          fmt(item.timed) + " / " + fmt(item.total), elapsed(item.seconds), k === "ordinary" ? elapsed(item.wait_seconds) : "含在收尾内",
          elapsed(item.span_seconds), fmt(item.receipts), fmt(item.tokens), fmt(item.credits), fmt(item.credits_per_receipt)];
        return "<tr>" + cells.map(function (n) {return "<td>" + esc(n) + "</td>";}).join("") + "</tr>";
      }).join("");
    }).join("");
  }
  function renderOverview() {
    var data = view.data || {}, b = data.batch || {}, source = data.source || {}, credit = data.credit || {};
    var all = jobs(), first = all.filter(firstRound);
    var processed = first.filter(roundDone).length, todo = first.length - processed;
    var attention = countWhere(isAttention), receipt = countWhere(hasReceipt), publishedLinks = countWhere(realLink);
    var form = countWhere(function (j) { return actionCount(j, "form"); });
    var formConfirmed = countWhere(function (j) { return actionCount(j, "form") && j.channel === "表单" && hasReceipt(j); });
    var email = countWhere(function (j) { return actionCount(j, "email"); });
    var emailConfirmed = countWhere(function (j) {
      return actionCount(j, "email") && j.channel === "邮件" && !!j.evidence && (j.status === "email_sent" || hasReceipt(j));
    });
    $("batch-id").textContent = value(b.id);
    $("batch-description").textContent = [
      brands().length ? "品牌 " + brands().join("、") : "",
      b.target !== undefined && b.target !== null ? "目标 " + value(b.target) : "",
      b.updated ? "更新于 " + dateText(b.updated, true) : ""
    ].filter(Boolean).join("  ·  ") || "查看处理进度、平台回执和公开链接核验。";
    var paused = !!b.paused;
    $("batch-state").classList.toggle("paused", paused);
    $("batch-state").innerHTML = '<span class="state-dot"></span>' + esc(paused ? "已暂停" : (b.phase || "运行中"));
    $("pause-button").innerHTML = icon(paused ? "play" : "pause") + '<span>' + (paused ? "恢复运行" : "暂停运行") + '</span>';
    $("pause-button").disabled = view.busy || view.snapshot || !!b.finished;
    $("pause-button").hidden = !!b.finished || view.snapshot;
    $("snapshot-button").disabled = !view.data || view.busy || view.exporting || view.snapshot;
    var notices = view.snapshot ? ["固定离线快照，数据不会自动刷新。"] : [];
    var signals = arr(b.signals);
    // 完整历史在事件区。这里仅保留当前节点，避免上一轮提示混进本轮。
    if (data.round_metrics) signals = signals.slice(0, 1);
    signals.forEach(function (s) {
      if (s && typeof s.message === "string") notices.push((s.kind ? String(s.kind) + " · " : "") + currentGuidance(s.message));
    });
    if (paused && b.pause_reason) notices.push("暂停原因：" + value(b.pause_reason));
    if (credit.stale && !b.finished) notices.push(credit.mode==="observe" ? "账户余额读数待刷新。" : "余额数据已过期，执行已暂停。");
    if (num(credit.balance) !== null && num(credit.threshold) !== null && credit.balance <= credit.threshold) {
      notices.push("余额已达到保留线。");
    }
    $("runtime-notice").textContent = notices.join("  ·  ");
    $("runtime-notice").hidden = !notices.length;
    $("flow-total").textContent = "首轮已处理 " + fmt(processed) + " / " + fmt(first.length) + (all.length > first.length ? " · 复用 " + fmt(all.filter(roundDone).length-processed) + " / " + fmt(all.length-first.length) : "");
    var progressBase = data.round_metrics ? all : first;
    var complete = progressBase.filter(roundDone).length;
    var progress = [["已处理（含阻塞）", complete, "done"], ["待办", progressBase.length - complete, "waiting"]];
    $("progress-bar").innerHTML = progress.map(function (p) {
      return '<span class="' + p[2] + '" style="width:' + (progressBase.length ? p[1] / progressBase.length * 100 : 0) + '%"></span>';
    }).join("");
    $("progress-bar").setAttribute("aria-label", progress.map(function (p) { return p[0] + " " + p[1] + " 项"; }).join("，"));
    $("progress-legend").innerHTML = progress.map(function (p) {
      return '<span><i class="' + p[2] + '"></i>' + p[0] + ' <b>' + fmt(p[1]) + '</b></span>';
    }).join("") + (attention ? '<span class="follow-count">需跟进 <b>' + fmt(attention) + '</b></span>' : "");
    var rounds = Array.from(new Set(all.map(function(j){return Number(j.round);}).filter(function(n){return n > 0;}))).sort(function(a,b){return a-b;});
    $("brand-progress").innerHTML = rounds.map(function(round){return brands().map(function (brand) {
      var list = all.filter(function (j) { return j.brand === brand && Number(j.round) === round; });
      if(!list.length) return "";
      var caption=(rounds.length>1?(round===1?"首轮 · ":"第 " + round + " 轮 · "):"")+brand;
      var done = list.filter(roundDone).length, pct = list.length ? done / list.length * 100 : 0;
      return '<div class="brand-progress-item"><div><strong>' + esc(caption) + '</strong><span>已处理 ' + fmt(done) +
        ' / ' + fmt(list.length) + ' · 待办 ' + fmt(list.length - done) + '</span></div><div class="brand-meter"><i style="width:' +
        pct + '%"></i></div></div>';
    }).join("");}).join("");
    $("source-note").textContent = [
      num(source.files) !== null ? fmt(source.files) + " 份源表" : "",
      num(source.checked) !== null ? "已查看 " + fmt(source.checked) + " 个候选站" : "",
      num(source.raw_rows) !== null ? "来源 " + fmt(source.raw_rows) + " 行" : "",
      num(source.roots) !== null ? fmt(source.roots) + " 个根域" : "",
      num(source.excluded) !== null ? "已排除 " + fmt(source.excluded) : "",
      num(source.remaining) !== null ? "剩余 " + fmt(source.remaining) : ""
    ].filter(Boolean).join("  ·  ");
    var steps = [
      ["filter", "候选整理", fmt(source.roots) + " 个根域"],
      ["list", "首轮处理", fmt(processed) + " / " + fmt(first.length) + " 项"],
      ["receipt", "站方回执", fmt(receipt) + " 项有回执"],
      ["shield", "公开外链", fmt(publishedLinks) + " 项已核验"]
    ];
    $("flow-track").innerHTML = steps.map(function (t, i) {
      return '<div class="flow-step"><div class="step-top"><span class="step-icon">' + icon(t[0]) +
        '</span><span class="step-index">0' + (i + 1) + '</span></div><div class="step-label">' +
        t[1] + '</div><div class="step-value">' + esc(t[2]) + '</div></div>';
    }).join("");
    renderRounds();
    var blocked = countWhere(function(j){return j.status === "blocked" || j.status === "verification";});
    var unknown = countWhere(function(j){return j.status === "unknown";});
    var retries = countWhere(function(j){return j.status === "retry";});
    var metrics = [
      ["已操作表单", form, "收件 " + fmt(formConfirmed) + " · 未收件或待核 " + fmt(form - formConfirmed)],
      ["受阻", blocked, "含 " + fmt(countWhere(function(j){return j.status === "verification";})) + " 项待验证 · 延后复查 " + fmt(retries)],
      ["结果不明", unknown, "仅核验原操作"],
      ["官方发信", emailConfirmed, "尝试 " + fmt(email) + " 项 · 未确认 " + fmt(email - emailConfirmed) + " 项"],
      ["站方有回执", receipt, "按收件证据统计"],
      ["已核验公开外链", publishedLinks, "公开页与目标链接均已核验"]
    ];
    $("metric-strip").innerHTML = metrics.map(function (m) {
      return '<div class="metric"><div class="metric-label">' + m[0] + '</div><div class="metric-value ' + ((m[0]==="受阻" || m[0]==="结果不明") && m[1]?"amber":"green") + '">' +
        fmt(m[1]) + '</div><div class="metric-caption">' + m[2] + '</div></div>';
    }).join("");
    var checks = arr(data.checks).filter(function (c) { return c.due && c.status !== "已执行"; }).slice().sort(function (a, b2) {
      return new Date(a.due) - new Date(b2.due);
    });
    $("next-check").textContent = b.next_check ? dateOnly(b.next_check) : (checks[0] ? dateOnly(checks[0].due) : "尚未安排");
    $("latest-date").textContent = dateOnly(b.latest);
    var detail = {};
    try {
      var raw = arr(data.checks)[0] && arr(data.checks)[0].detail;
      detail = typeof raw === "string" ? JSON.parse(raw) : (raw || {});
    } catch (_) {}
    var estimated = Number(detail.estimated);
    $("estimate-note").textContent = b.latest && Number.isFinite(estimated) && estimated > 0 ?
      "含 " + fmt(estimated) + " 项暂估" : (b.latest && detail.estimated === 0 ? "依据已知日期" : "");
    $("last-updated").textContent = view.snapshot ?
      "离线快照" + (window.SPD_SNAPSHOT_AT ? "  ·  保存于 " + dateText(window.SPD_SNAPSHOT_AT, true) : "") :
      "每 10 秒刷新" + (b.updated ? "  ·  数据更新 " + dateText(b.updated, true) : "");
  }
  function renderAttention() {
    var groups = new Map();
    jobs().filter(isAttention).forEach(function (j) {
      var reason = j.reason ? value(j.reason) : statusLabel(j.status);
      var key = j.status + "\u0000" + reason;
      if (!groups.has(key)) groups.set(key, {status: j.status, reason: reason, count: 0});
      groups.get(key).count++;
    });
    view.attention = Array.from(groups.values()).sort(function (a, b) { return b.count - a.count; });
    var shown = view.attention.slice(0, 5);
    $("attention-list").innerHTML = shown.length ? shown.map(function (g, i) {
      return '<button type="button" class="attention-item" data-attention="' + i + '">' +
        '<span class="attention-name" title="' + esc(g.reason) + '">' + esc(g.reason) + '</span>' +
        '<span class="attention-count">' + fmt(g.count) + '</span></button>';
    }).join("") + (view.attention.length > 5 ? '<p class="panel-note">另有 ' + fmt(view.attention.length - 5) + ' 类原因，可在任务明细筛选。</p>' : "") :
      '<p class="empty">暂无需要处理的任务。</p>';
  }
  var verificationStages = {
    desktop_ready: ["等待主控收尾", ""], desktop_running: ["全屏处理中", ""],
    desktop_resolved: ["已核对回执", "good"], desktop_uncertain: ["结果待核", "warn"],
    desktop_stopped: ["本站已停止", "warn"], desktop_verification: ["原页待处理", ""],
    queued: ["已排队", ""], pending: ["待执行", "warn"], busy: ["工具忙", "warn"],
    unavailable: ["不可用", "bad"], agent_needed: ["需要视觉核对", "warn"],
    observed: ["已观察", ""], human: ["人工接管", "warn"],
    awaiting_proof: ["待核验证据", "warn"], verified: ["已核对", ""],
    host_action: ["等待宿主操作", "warn"], joint_check: ["待随表单核验", "warn"],
    attempted: ["已操作，未确认通过", "warn"],
    missing_page: ["未找到页面", "warn"], protected: ["验证受保护", "warn"],
    returned: ["已回报", ""], interrupted: ["已中断", "bad"],
    closing: ["收尾处理中", ""], av_running: ["AV 核对中", ""], sc_running: ["SC 核对中", ""],
    unresolved: ["本轮未解决", "warn"], approval_required: ["需外部审批，已跳过", ""],
    restricted: ["站方限制，已跳过", ""], deferred: ["本轮暂未处理", ""]
  };
  var automaticVerificationStages = ["closing", "av_running", "sc_running", "unresolved", "approval_required", "restricted", "deferred",
    "host_action", "joint_check", "attempted"];
  function hasVerificationCount(n) { return Number.isInteger(n) && n >= 0; }
  function hasActionStats() {
    var stats = view.data && view.data.verification_stats;
    return !!stats && typeof stats === "object" && !Array.isArray(stats) &&
      ["av_actions", "sc_actions", "joint"].some(function (key) { return hasVerificationCount(stats[key]); });
  }
  function renderVerificationStats() {
    var stats = view.data && view.data.verification_stats;
    var fields = [
      [stats && stats.gate !== undefined ? "验证或收尾" : "验证站数", "queued"],
      ["遇到验证", "gate"], ["桌面收尾", "desktop"],
      [stats && stats.gate !== undefined ? "AV 参与" : "AV 实际回报", "av", "Agent Verify"],
      ["AV 已尝试", "av_attempts"], ["AV 确认通过", "av_passed"], ["Computer Use 已接单", "cu"],
      ["AV 已操作", "av_actions", "Agent Verify 实际操作原页的站数", "action"],
      ["SC 已接单", "sc", "Skydive"],
      ["SC 操作已核实", "sc_actions", "Skydive 有已核实页面操作的站数", "action"],
      ["需随表单核验", "joint", "需回原表单继续核验的站数", "wait"],
      ["组件曾勾选", "widget", "控件状态可能过期，未确认表单校验"],
      ["站方验证通过", "passed", "站方明确确认通过的站数", "pass"], ["已恢复表单", "resumed"], ["恢复后新增站方收件", "confirmed"],
      ["未解决", "unresolved"], ["AV 总耗时", "av_seconds", "Agent Verify", true], ["SC 总耗时", "sc_seconds", "Skydive", true]
    ];
    var valid = fields.filter(function (f) {
      if (!stats || typeof stats !== "object" || Array.isArray(stats)) return false;
      var n = stats[f[1]];
      return f[3] === true ? num(n) !== null && n >= 0 : hasVerificationCount(n);
    });
    var visible = valid.some(function (f) { return stats[f[1]] > 0; });
    $("verification-stats").hidden = !visible;
    $("verification-stats").innerHTML = visible ? valid.map(function (f) {
      var n = stats[f[1]], display = f[3] === true ? assistTime(n) : fmt(n);
      var tone = typeof f[3] === "string" ? "stat-" + f[3] : "";
      return '<span' + (tone ? ' class="' + tone + '"' : "") + (f[2] ? ' title="' + esc(f[2]) + '"' : "") + '>' + esc(f[0]) +
        ' <b>' + esc(display) + '</b></span>';
    }).join("") : "";
    return visible;
  }
  function verificationSubmission(v, job) {
    if (job && hasReceipt(job)) return "站方已收件";
    if (job && job.status === "reported") return "用户报告已提交";
    if (job && job.status === "email_sent" && job.evidence) return "已记录发信，收件待核";
    if (v.readonly === true || (job && job.status === "unknown")) return "结果不明，提交未确认";
    if (!job) return "未见对应任务记录";
    if (["accepted", "pending", "scheduled", "published"].indexOf(job.status) >= 0) return "记录称已提交，回执待核";
    if (actionCount(job, "form") || actionCount(job, "email")) return "有操作记录，提交未确认";
    return "未记录提交";
  }
  function verificationToolCount(n, kind) {
    if (num(n) === null || n < 0 || Math.floor(n) !== n) return "无记录";
    if (!n) return kind === "sky" ? "无执行记录" : "无执行或回报记录";
    return kind === "sky" ? "已执行 " + fmt(n) + " 次" : "已记录 " + fmt(n) + " 次执行或回报";
  }
  function agentActivity(v) {
    if (!hasVerificationCount(v.av_actions)) return esc(verificationToolCount(v.agent_reviews, "agent"));
    var report = !hasVerificationCount(v.agent_reviews) ? "回报未记录" :
      (v.agent_reviews ? "已回报 " + fmt(v.agent_reviews) + " 次" : "无回报记录");
    var action = v.av_actions ? "已操作原页" : "未记录原页操作";
    return esc(report) + "<br>" + esc(action);
  }
  function skyActivity(v) {
    var hasAction = hasVerificationCount(v.sc_actions), text;
    if (!Number.isInteger(v.skydive_started) || !Number.isInteger(v.skydive_matches) ||
        (!v.skydive_runs && !v.skydive_reason)) {
      text = hasAction ? (hasVerificationCount(v.skydive_runs) ? "启动 " + fmt(v.skydive_runs) + " 次" : "启动记录未提供") :
        verificationToolCount(v.skydive_runs, "sky");
    } else {
      text = "启动 " + fmt(v.skydive_runs) + " · 确认接单 " + fmt(v.skydive_started) +
        (hasAction ? " · 匹配观察 " : " · 核对成功 ") + fmt(v.skydive_matches);
      if (v.skydive_seconds && Number.isFinite(Number(v.skydive_seconds))) text += " · 本次 " + Number(v.skydive_seconds) + " 秒";
    }
    return esc(text) + (hasAction ? "<br>" + (v.sc_actions ? "操作已核实" : "未见已核实操作") : "") +
      (v.skydive_note ? "<br>" + esc(v.skydive_note) : "");
  }
  function renderVerifications() {
    var list = arr(view.data && view.data.verifications).filter(function (v) { return v && typeof v === "object"; });
    var hasStats = renderVerificationStats();
    $("verification-handoff").hidden = !list.length && !hasStats;
    $("verification-count").hidden = !list.length;
    $("verification-note").hidden = !list.length && !(hasStats && hasActionStats());
    $("verification-table-wrap").hidden = !list.length;
    if (!list.length) {
      view.verificationPage = 0;
      $("verification-body").innerHTML = "";
      $("verification-pager").hidden = true;
      return;
    }
    var pages = Math.ceil(list.length / VERIFICATION_SIZE);
    view.verificationPage = Math.min(view.verificationPage, pages - 1);
    var start = view.verificationPage * VERIFICATION_SIZE;
    var byId = new Map();
    jobs().forEach(function (j) {
      if (j && j.id !== undefined && j.id !== null) byId.set(String(j.id), j);
    });
    $("verification-count").textContent = fmt(list.length) + " 项";
    $("verification-body").innerHTML = list.slice(start, start + VERIFICATION_SIZE).map(function (v) {
      var closing = v.closing_owner === "lead";
      var passed = v.stage === "verified" && v.handoff === "verified";
      var stage = passed && v.widget ? ["组件曾勾选，提交前需回读", "warn"] : passed ? ["站方验证通过", "good"] :
        (Object.prototype.hasOwnProperty.call(verificationStages, v.stage) ? verificationStages[v.stage] : null);
      var automatic = automaticVerificationStages.indexOf(v.stage) >= 0;
      var oldObservedLabel = v.stage === "observed" && v.label === "已核对提示，待人工处理";
      var shownLabel = automatic || oldObservedLabel || passed ? "" : v.label;
      var stageText = value(shownLabel || (stage && stage[0]) || v.stage);
      var tone = stage ? stage[1] : "";
      var label = shownLabel && shownLabel !== stageText ? '<small>' + esc(value(shownLabel)) + '</small>' : "";
      var readonly = v.readonly === true ? '<small class="verification-readonly">仅核验，勿重复提交</small>' : "";
      var observation = v.observation ? '<small>' +
        (hasVerificationCount(v.av_actions) || hasVerificationCount(v.sc_actions) ? "页面记录" : "只读观察") +
        ' · ' + esc(value(v.observation)) + '</small>' : "";
      var joint = v.joint === true && v.stage !== "joint_check" ? '<small class="verification-joint">需随表单核验</small>' : "";
      var job = v.id !== undefined && v.id !== null ? byId.get(String(v.id)) : null;
      var owner = v.tool === "computer_use" ? "Computer Use" : v.tool === "skydive" ? "Skydive" : "主控";
      var meta = job && job.stage_evidence;
      var desktopTime = meta ? (job.closing_partial_seconds != null ? "仅末段 " + duration(job.closing_partial_seconds) :
        duration(job.closing_work_seconds)) : (v.closing_seconds ? esc(v.closing_seconds) + " 秒" : "未知");
      var desktopText = '<small>' + owner + " · " + desktopTime + '</small>' +
        '<small>匹配请求 ' + fmt(meta ? meta.closing_requests : v.closing_requests) + ' 次 · ' +
        (v.closing_restored === "yes" ? "窗口已恢复" : "窗口待核") + '</small>';
      if (v.av_stage || (meta && meta.av_stage)) desktopText += '<small>AV · ' + agentActivity(v) + '</small>';
      if (owner !== "Skydive" && v.skydive_started) desktopText += '<small>SC 已接单</small>';
      return '<tr><td><strong>' + esc(value(v.domain)) + '</strong>' +
        (v.round !== undefined && v.round !== null ? '<small>第 ' + esc(value(v.round)) + ' 轮</small>' : "") + '</td>' +
        '<td><strong>' + esc(value(v.brand)) + '</strong><small>' + esc(value(v.entry)) + '</small></td>' +
        '<td><span class="status ' + tone + '"><i class="status-dot"></i>' + esc(stageText) + '</span>' + label + joint + readonly + observation + '</td>' +
        '<td>' + esc(verificationSubmission(v, job)) + '</td>' +
        '<td>' + (closing ? desktopText : '<small>Skydive · ' + skyActivity(v) + '</small>' +
        '<small>Agent Verify · ' + agentActivity(v) + '</small>' +
        (v.tool ? '<small>记录工具 · ' + esc(value(v.tool)) + '</small>' : "")) + '</td>' +
        '<td>' + esc(value(currentGuidance(v.next))) + '</td></tr>';
    }).join("");
    $("verification-page").textContent = (start + 1) + "–" + Math.min(start + VERIFICATION_SIZE, list.length) + " / " + list.length + " 项";
    $("verification-pager").hidden = pages <= 1;
    $("verification-prev").disabled = view.verificationPage === 0;
    $("verification-next").disabled = view.verificationPage >= pages - 1;
  }
  function assistCount(n) {
    return Number.isInteger(n) && n >= 0 ? fmt(n) : "—";
  }
  function assistTime(n) {
    if (num(n) === null || n < 0) return "未记录";
    return n < 60 ? fmt(n) + " 秒" : duration(n);
  }
  function renderControlAssist() {
    var a = view.data && view.data.control_assist;
    var available = !!a && typeof a === "object" && !Array.isArray(a);
    $("control-assist").hidden = !available;
    if (!available) {
      view.controlAssistPage = 0;
      $("control-assist-metrics").innerHTML = "";
      $("control-assist-stages").innerHTML = "";
      $("control-assist-rows").innerHTML = "";
      $("control-assist-details").hidden = true;
      return;
    }
    var launched = Number.isInteger(a.launched) && a.launched >= 0 ? a.launched : null;
    var rate = num(a.rate);
    var metrics = [
      ["解决率", rate !== null && rate >= 0 && rate <= 100 ? fmt(rate) + "%" : "未统计"],
      ["平均耗时", assistTime(a.average_seconds)],
      ["总耗时", assistTime(a.total_seconds)]
    ];
    $("control-assist-metrics").innerHTML = launched > 0 ? metrics.map(function (m) {
      return '<div class="timing-item"><small>' + esc(m[0]) + '</small><strong>' + esc(m[1]) + '</strong></div>';
    }).join("") : '<p class="control-assist-empty">' + (launched === 0 ? "暂无样本" : "调用数量未记录") + '</p>';
    var stages = [["无法操作", "eligible"], ["已调用", "launched"], ["确认接单", "accepted"],
      ["有效观察", "observed"], ["已解决", "resolved"], ["待核实", "pending"]];
    $("control-assist-stages").innerHTML = stages.map(function (s) {
      return '<span>' + esc(s[0]) + ' <b>' + esc(assistCount(a[s[1]])) + '</b></span>';
    }).join("");
    var list = arr(a.details).filter(function (d) { return d && typeof d === "object" && !Array.isArray(d); });
    $("control-assist-details").hidden = !list.length;
    var pages = Math.max(1, Math.ceil(list.length / CONTROL_ASSIST_SIZE));
    view.controlAssistPage = Math.min(view.controlAssistPage, pages - 1);
    var start = view.controlAssistPage * CONTROL_ASSIST_SIZE;
    $("control-assist-rows").innerHTML = list.slice(start, start + CONTROL_ASSIST_SIZE).map(function (d) {
      return '<div class="control-assist-row"><div><strong>' + esc(value(d.brand)) + ' · ' + esc(value(d.domain)) +
        '</strong><small>' + esc(value(d.control)) + (d.id !== undefined && d.id !== null && d.id !== "" ? ' · ' + esc(value(d.id)) : '') +
        '</small></div><span>' + esc(value(d.stage)) + '</span><small>' + esc(assistTime(d.seconds)) + '</small></div>';
    }).join("");
    $("control-assist-pager").hidden = pages <= 1;
    $("control-assist-page").textContent = list.length ? (start + 1) + "–" + Math.min(start + CONTROL_ASSIST_SIZE, list.length) + " / " + list.length + " 项" : "";
    $("control-assist-prev").disabled = view.controlAssistPage === 0;
    $("control-assist-next").disabled = view.controlAssistPage >= pages - 1;
  }
  function renderMatrix() {
    var all = jobs(), bs = brands(), query = view.matrixQuery.toLowerCase();
    var ds = domains().filter(function (d) { return d.toLowerCase().indexOf(query) >= 0; });
    var pages = Math.max(1, Math.ceil(ds.length / MATRIX_SIZE));
    view.matrixPage = Math.min(view.matrixPage, pages - 1);
    var start = view.matrixPage * MATRIX_SIZE, shown = ds.slice(start, start + MATRIX_SIZE);
    $("matrix-head").innerHTML = '<tr><th scope="col">平台</th>' + bs.map(function (b) {
      return '<th scope="col">' + esc(b) + '</th>';
    }).join("") + '</tr>';
    var latest = new Map();
    all.forEach(function (j, index) {
      var key = JSON.stringify([String(j.domain || ""), String(j.brand || "")]), prev = latest.get(key);
      if (!prev || Number(j.round) > Number(prev.job.round) ||
          (Number(j.round) === Number(prev.job.round) && String(j.updated || "") >= String(prev.job.updated || ""))) {
        latest.set(key, {job: j, index: index});
      }
    });
    $("matrix-body").innerHTML = shown.length ? shown.map(function (d) {
      return '<tr><td title="' + esc(d) + '">' + esc(d) + '</td>' + bs.map(function (b) {
        var item = latest.get(JSON.stringify([d, b]));
        if (!item) return '<td class="matrix-zero">—</td>';
        var j = item.job, text = statusLabel(j.status), tone = "neutral";
        if (["accepted", "published"].indexOf(j.status) >= 0) tone = "good";
        if (["pending", "scheduled", "verification", "retry"].indexOf(j.status) >= 0) tone = "warn";
        if (["blocked", "unknown"].indexOf(j.status) >= 0) tone = "bad";
        if (j.status === "active" || j.status === "email_sent") tone = "blue";
        if (realLink(j)) { text = "外链已验"; tone = "good"; }
        if (view.matrixMode === "verified") {
          text = realLink(j) ? "已核验" : (j.public_url ? "待核验" : "未提供页面");
          tone = realLink(j) ? "good" : (j.public_url ? "warn" : "neutral");
        }
        if(j.check_state === "unreachable"){text = "待补查"; tone="warn";}
        var title = d + "，" + b + "，第 " + value(j.round) + " 轮，" + value(j.reason);
        return '<td><button type="button" class="matrix-state ' + tone + '" data-matrix-job="' + item.index +
          '" title="' + esc(title) + '" aria-label="' + esc(title + "，查看详情") + '">' + esc(text) + '</button></td>';
      }).join("") + '</tr>';
    }).join("") : '<tr><td class="empty" colspan="' + (bs.length + 1) + '">暂无匹配的平台。</td></tr>';
    $("matrix-page").textContent = ds.length ? (start + 1) + "–" + Math.min(start + MATRIX_SIZE, ds.length) + " / " + ds.length + " 个平台" : "0 个平台";
    $("matrix-prev").disabled = view.matrixPage === 0;
    $("matrix-next").disabled = view.matrixPage >= pages - 1;
  }
  function fillSelect(id, options, placeholder, selected) {
    var el = $(id);
    var html = '<option value="">' + placeholder + '</option>' + options.map(function (o) {
      return '<option value="' + esc(o[0]) + '">' + esc(o[1]) + '</option>';
    }).join("");
    if (el.innerHTML !== html) el.innerHTML = html;
    el.value = selected;
  }
  function renderSelects() {
    fillSelect("domain-filter", domains().map(function (d) { return [d, d]; }), "全部平台", view.domain);
    fillSelect("brand-filter", brands().map(function (b) { return [b, b]; }), "全部品牌", view.brand);
    fillSelect("status-filter", stateOrder.map(function (s) { return [s, labels[s]]; }), "全部状态", view.status);
  }
  function matches(j) {
    if (view.domain && String(j.domain || "") !== view.domain) return false;
    if (view.brand && String(j.brand || "") !== view.brand) return false;
    if (view.status && j.status !== view.status) return false;
    if (view.quick === "attention" && !isAttention(j)) return false;
    if (view.quick === "pending" && j.status !== "pending") return false;
    if (view.quick === "published" && j.status !== "published") return false;
    if (view.quick === "verified" && !realLink(j)) return false;
    var q = view.query.trim().toLowerCase();
    return !q || [j.domain, j.brand, j.reason, j.next, j.routing_reason, j.id].map(value).join(" ").toLowerCase().indexOf(q) >= 0;
  }
  function renderJobs() {
    renderSelects();
    var filtered = jobs().map(function (j, i) { return {job: j, index: i}; }).filter(function (x) { return matches(x.job); });
    var pages = Math.max(1, Math.ceil(filtered.length / JOB_SIZE));
    view.page = Math.min(view.page, pages - 1);
    var start = view.page * JOB_SIZE;
    var shown = filtered.slice(start, start + JOB_SIZE);
    $("job-count").textContent = fmt(filtered.length) + " / " + fmt(jobs().length) + " 项";
    $("jobs-body").innerHTML = shown.length ? shown.map(function (x) {
      var j = x.job, next = value(currentGuidance(j.next));
      return '<tr><td>' + esc(value(j.domain)) + '</td><td>' + esc(value(j.brand)) + '</td><td>' +
        statusBadge(j.status) + '</td><td>' + receiptText(j) + '</td><td>' + publicText(j) +
        '</td><td class="next-cell" title="' + esc(next) + '">' + esc(next) +
        '</td><td><button type="button" class="detail-button" data-job-index="' + x.index + '">详情 ' + icon("chevron") + '</button></td></tr>';
    }).join("") : '<tr><td colspan="7" class="empty">没有符合当前筛选的任务。</td></tr>';
    $("jobs-page").textContent = filtered.length ? (start + 1) + "–" + Math.min(start + JOB_SIZE, filtered.length) + " / " + filtered.length + " 项" : "0 项";
    $("jobs-prev").disabled = view.page === 0;
    $("jobs-next").disabled = view.page >= pages - 1;
    document.querySelectorAll("[data-quick]").forEach(function (b) {
      var active = b.dataset.quick === view.quick;
      b.classList.toggle("selected", active);
      b.setAttribute("aria-pressed", String(active));
    });
  }
  function renderReview() {
    var data = view.data || {};
    var review = arr(data.review);
    $("review-list").innerHTML = review.length ? review.map(function (r) {
      return '<div class="review-item"><strong>' + esc(value(r.reason)) + '</strong><span class="count-pill">' +
        fmt(r.count) + ' 次</span><p>' + esc(value(r.advice)) + '</p></div>';
    }).join("") : '<p class="empty">暂无复盘记录。</p>';
    var c = data.credit || {}, balance = num(c.balance), initial = num(c.initial), threshold = num(c.threshold);
    var percent = balance !== null && initial > 0 ? Math.max(0, Math.min(100, balance / initial * 100)) : 0;
    var decrease = balance !== null && initial !== null ? initial - balance : null;
    $("cost-content").innerHTML = '<div class="cost-main"><strong>' + fmt(balance) + '</strong><span>' + (data.batch && data.batch.finished ? '结批时余额' : view.snapshot ? '保存时余额' : '当前余额') + '</span></div>' +
      '<div class="balance-meter" aria-label="余额占初始余额比例"><span style="width:' + percent + '%"></span></div>' +
      '<div class="cost-meta"><span>初始 ' + fmt(initial) + '</span><span>' + (c.mode==="observe" ? "本批只统计用量" : "保留线 " + fmt(threshold)) + '</span></div>' +
      '<div class="cost-meta"><span>' + (decrease !== null && decrease < 0 ? "余额净增加 " + fmt(-decrease) : "余额净减少 " + fmt(decrease)) +
      '</span><span>' + (c.stale ? "数据可能过期" : (c.updated ? dateText(c.updated, true) : "")) + '</span></div>' +
      (threshold !== null ? '<div class="cost-meta"><span>距保留线 ' + fmt(balance !== null ? balance - threshold : null) + '</span></div>' : '') +
      '<p class="cost-note">余额变化可能包含其他使用，无法单独归因于本批次。</p>';
    var cost = data.round_metrics && data.round_metrics.cost;
    if (cost) $("cost-content").innerHTML +=
      '<div class="cost-meta"><span>每任务平均 Token</span><strong>' + fmt(cost.tokens_per_job) + '</strong></div>' +
      '<div class="cost-meta"><span>每次收件 Credits</span><strong>' + fmt(cost.credits_per_receipt) + '</strong></div>' +
      '<div class="cost-meta"><span>每条已核验外链 Credits</span><strong>' + fmt(cost.credits_per_link) + '</strong></div>' +
      '<p class="cost-note">仅计算可直接归属的用量。没有样本或缺少用量时显示“—”。</p>';
    var checks = arr(data.checks).slice().sort(function (a, b) { return new Date(a.due) - new Date(b.due); });
    $("checks-list").innerHTML = checks.length ? checks.slice(0, 10).map(function (c) {
      return '<div class="timeline-item"><i class="timeline-dot"></i><div><strong>' + esc(value(c.kind)) +
        '</strong><p>' + esc(value(c.status)) + '</p><time>' + esc(dateText(c.due)) + '</time></div></div>';
    }).join("") : '<p class="empty">暂无检查或验收安排。</p>';
    var events = arr(data.events).slice().sort(function (a, b) { return new Date(b.at) - new Date(a.at); });
    $("events-list").innerHTML = events.length ? events.slice(0, 8).map(function (e) {
      return '<div class="timeline-item"><i class="timeline-dot"></i><div><time>' + esc(dateText(e.at)) +
        '</time><p>' + esc(value(e.message)) + '</p></div></div>';
    }).join("") : '<p class="empty">暂无动态记录。</p>';
  }
  function duration(seconds) {
    if (num(seconds) === null) return "未知";
    var n = Math.max(0, Math.round(seconds)), h = Math.floor(n / 3600), m = Math.floor(n % 3600 / 60);
    return (h ? h + " 小时 " : "") + (m ? m + " 分 " : "") + (n % 60) + " 秒";
  }
  function median(numbers) {
    var a = numbers.slice().sort(function (x, y) { return x - y; }), n = a.length;
    return !n ? null : n % 2 ? a[Math.floor(n / 2)] : (a[n / 2 - 1] + a[n / 2]) / 2;
  }
  function renderTiming() {
    var all = jobs(), fields = [["initial_seconds","首次处理"],["recheck_seconds","补查"],["wait_seconds","等待"],["elapsed_seconds","整体跨度"]];
    $("timing-content").innerHTML = fields.map(function (f) {
      var values = all.map(function (j) { return num(j[f[0]]); }).filter(function (n) { return n !== null; });
      return '<div class="timing-item"><small>' + f[1] + '</small><strong>' + duration(median(values)) +
        '</strong><span>有记录 ' + fmt(values.length) + ' / ' + fmt(all.length) + ' 项</span></div>';
    }).join("");
    var rounds = Array.from(new Set(all.map(function (j) { return Number(j.round); }).filter(function (n) { return n > 0; }))).sort(function (a,b) { return a-b; });
    var rows = [];
    rounds.forEach(function (round) { brands().forEach(function (brand) {
      var list = all.filter(function (j) { return Number(j.round) === round && j.brand === brand; });
      if (!list.length) return;
      var blocked = list.filter(function (j) { return ["blocked","verification","unknown","retry"].indexOf(j.status) >= 0; }).length;
      var done = list.filter(roundDone).length, receipts = list.filter(hasReceipt).length;
      rows.push('<div class="round-row"><strong>第 ' + round + ' 轮 · ' + esc(brand) + '</strong><span>已处理 ' + fmt(done) + ' / ' + fmt(list.length) +
        ' · 有回执 ' + fmt(receipts) + ' · 待跟进 ' + fmt(blocked) + '</span></div>');
    }); });
    var estimated = all.filter(function (j) { return /^events_/.test(j.timing_source || ""); }).length;
    $("round-review").innerHTML = (estimated ? '<p class="panel-note">' + fmt(estimated) + ' 项首次处理时间来自历史事件估算，补查和等待未知。</p>' : "") + rows.join("");
  }
  function visibleStages(j) {
    var entries = [];
    arr(view.data && view.data.events).slice().reverse().forEach(function (e) {
      var msg = String(e.message || ""), label = "";
      if (msg.indexOf(" 接办 ") >= 0) {
        var claim = msg.split(" 接办 ")[1].split(" · ");
        if (claim[0] === j.brand && claim[1] === j.domain) label = "接办";
      } else {
        var parts = msg.split(" · ");
        if (parts[0] === j.brand && parts[1] === j.domain && parts.length >= 3) {
          label = sourceStates[parts[2]] || (/^blocked [—-]/.test(parts[2]) ? "受阻" : "");
        }
      }
      if (label && (!entries.length || entries[entries.length - 1].label !== label)) entries.push({at:e.at,label:label});
    });
    return entries.length ? entries.map(function (e) { return esc(dateText(e.at, true)) + " · " + esc(e.label); }).join("<br>") : "—";
  }
  function evidenceDetail(j) {
    var m = j.stage_evidence, v = j.visual || {};
    if (!m) return "";
    var out = "";
    if (m.verification) out += field("验证证据", "AV 尝试 " + fmt(m.av_attempts) + " · 实际操作 " + fmt(m.av_actions) +
        " · 通过 " + fmt(m.av_passed) + (v.widget ? " · 组件曾勾选" : ""));
    if (j.closing_owner === "lead") {
      var accepted = m.closing_accepted === true ? "已接单" : m.closing_accepted === false ? "未接单" : "接单待核";
      out += field("前台收尾", (m.closing_tool === "computer_use" ? "Computer Use" : m.closing_tool === "skydive" ? "Skydive" : "主控") +
        " · " + accepted + " · 匹配请求 " + fmt(m.closing_requests) + " · " +
        (j.closing_partial_seconds != null ? "仅末段 " + duration(j.closing_partial_seconds) : "收尾操作 " + duration(j.closing_work_seconds)) +
        " · 收尾跨度 " + duration(j.closing_span_seconds));
    }
    return out;
  }
  function timingDetail(j) {
    var sources = {spans:"分段记录",spans_partial:"部分分段记录无效",events_first_conclusion:"首个明确结论估算",events_next_start:"同品牌下一站估算",unavailable:"无记录"};
    return esc("首次处理 " + duration(j.initial_seconds) + " · 补查 " + duration(j.recheck_seconds) +
      " · 等待 " + duration(j.wait_seconds) + " · 整体跨度 " + duration(j.elapsed_seconds)) +
      '<br><span class="muted">' + esc(j.timing_note || sources[j.timing_source] || "旧记录无分段计时") +
      (j.timing_running ? " · 计时中" : "") + '</span>';
  }
  function field(label, contents) {
    return '<div class="detail-field"><dt>' + esc(label) + '</dt><dd>' + contents + '</dd></div>';
  }
  function openDetail(index, trigger) {
    var j = jobs()[index];
    if (!j) return;
    var site = arr(view.data.sites).find(function (s) { return s.domain === j.domain; }) || {};
    view.detailKey = j.id !== undefined ? String(j.id) : null;
    view.detailTrigger = trigger;
    $("detail-title").textContent = value(j.domain) + " · " + value(j.brand);
    $("detail-content").innerHTML = '<div class="detail-next"><small>下一步</small><p>' + esc(value(currentGuidance(j.next))) +
      (j.status === "retry" ? '<br><span class="muted">延后只读复查，不重复提交。</span>' : "") +
      '</p></div><dl>' +
      field("当前状态", statusBadge(j.status)) +
      field("证据记录", (j.status === "reported" ? "用户报告 · " : hasReceipt(j) ? "站方原生回执 · " : "其它记录 · ") + esc(value(j.evidence))) +
      field("阶段记录", visibleStages(j)) +
      field("处理时间", timingDetail(j)) + evidenceDetail(j) +
      field("分配理由", esc(value(j.routing_reason))) +
      field("恢复入口", linkValue(j.handover)) +
      field("阻塞或说明", esc(value(j.reason))) +
      field("提交目标", linkValue(j.target)) +
      field("平台入口", linkValue(j.entry || site.entry)) +
      field("公开页面", linkValue(j.public_url)) +
      field("页面上的目标链接", typeof j.outbound === "boolean" ? (j.outbound ? "已找到" : "未找到") : linkValue(j.outbound)) +
      field("上次核实有效", esc(dateText(j.last_verified))) +
      field("最近复查", esc(value(j.check_note))) +
      field("核查时间", esc(dateText(j.check_at))) +
      field("链接核验", realLink(j) ? "已核验" : (j.verified ? "证据不完整" : "尚未核验")) +
      field("收录核验", j.indexed && realLink(j) ? "已确认收录" : "尚未确认收录") +
      field("提交方式", esc(value(j.channel))) +
      field("负责人", esc(value(j.owner))) +
      field("轮次 / 尝试次数", esc(value(j.round)) + " / " + esc(value(j.attempts))) +
      field("表单动作 / 邮件动作", esc(value(j.form)) + " / " + esc(value(j.email))) +
      field("注册 / 登录链接请求", fmt(j.registration || 0) + " / " + fmt(j.login || 0)) +
      field("预计公开日", esc(value(j.expected))) +
      field("来源", esc(value(site.source)) + " · 行 " + esc(value(site.row))) +
      field("筛选说明", esc(value(site.reason))) +
      field("更新时间", esc(dateText(j.updated))) +
      field("任务编号", esc(value(j.id))) + '</dl>';
    if (!$("detail-dialog").open) $("detail-dialog").showModal();
    $("close-detail").focus();
  }
  function clearFilters() {
    view.domain = ""; view.brand = ""; view.status = ""; view.query = ""; view.quick = "all"; view.page = 0;
    $("job-search").value = "";
  }
  function renderAll() {
    renderOverview(); renderVerifications(); renderControlAssist(); renderAttention(); renderMatrix(); renderJobs(); renderReview(); renderTiming();
  }
  async function refresh() {
    if (view.snapshot || view.fetching) return;
    view.fetching = true;
    try {
      var response = await fetch("/api/state", {cache: "no-store"});
      if (!response.ok) throw new Error("读取失败（" + response.status + "）");
      var data = await response.json();
      if (!data || typeof data !== "object" || !data.batch) throw new Error("数据格式异常");
      var signature = JSON.stringify(data);
      view.data = data;
      if (signature !== view.lastSignature) {
        view.lastSignature = signature;
        renderAll();
      }
      connection(true);
      $("pause-button").disabled = view.busy;
      if (!view.busy) setError("");
    } catch (e) {
      connection(false);
      setError("无法读取本机状态。保留上次数据，稍后自动重试。");
      $("pause-button").disabled = true;
    } finally { view.fetching = false; }
  }
  $("pause-button").addEventListener("click", async function () {
    if (view.snapshot || !view.data || view.busy) return;
    var action = view.data.batch.paused ? "resume" : "pause";
    var actionError = "";
    view.busy = true;
    $("pause-button").disabled = true;
    try {
      var response = await fetch("/api/" + action, {
        method: "POST", headers: {"Content-Type": "application/json", "X-Local-Action": "1"}, body: "{}"
      });
      if (!response.ok) throw new Error("操作失败（" + response.status + "）");
      setError("");
      view.lastSignature = "";
    } catch (e) {
      actionError = "操作失败，请检查本机服务后重试。";
    } finally {
      view.busy = false;
      await refresh();
      if (actionError) setError(actionError);
      if (view.data && !$("connection").classList.contains("offline")) $("pause-button").disabled = false;
    }
  });
  $("snapshot-button").addEventListener("click", async function () {
    if (view.snapshot || !view.data || view.busy || view.exporting) return;
    view.exporting = true;
    $("snapshot-button").disabled = true;
    var captured = JSON.stringify(view.data), at = new Date().toISOString();
    try {
      var responses = await Promise.all([fetch("/style.css"), fetch("/app.js")]);
      if (responses.some(function (r) { return !r.ok; })) throw new Error("资源读取失败");
      var assets = await Promise.all(responses.map(function (r) { return r.text(); }));
      var clone = document.documentElement.cloneNode(true);
      clone.querySelectorAll("script").forEach(function (el) { el.remove(); });
      var css = document.createElement("style");
      css.textContent = assets[0];
      clone.querySelector('link[rel="stylesheet"]').replaceWith(css);
      clone.querySelectorAll("dialog[open]").forEach(function (el) { el.removeAttribute("open"); });
      var state = document.createElement("script");
      var safe = captured.replace(/[<>&\u2028\u2029]/g, function (c) {
        return String.fromCharCode(92) + "u" + c.charCodeAt(0).toString(16).padStart(4, "0");
      });
      state.textContent = "window.SPD_SNAPSHOT=" + safe + ";window.SPD_SNAPSHOT_AT=" + JSON.stringify(at) + ";";
      var app = document.createElement("script");
      app.textContent = assets[1].replace(/<\/script/gi, "<" + String.fromCharCode(92) + "/script");
      var body = clone.querySelector("body");
      body.appendChild(state);
      body.appendChild(app);
      var blob = new Blob(["<!doctype html>", clone.outerHTML], {type: "text/html;charset=utf-8"});
      var url = URL.createObjectURL(blob), a = document.createElement("a");
      a.href = url;
      a.download = "外链工作台-" + String(view.data.batch.id || "快照").replace(/[^a-zA-Z0-9_-]/g, "_") + ".html";
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      setError("");
    } catch (_) {
      setError("保存快照失败，请检查本机服务后重试。");
    } finally {
      view.exporting = false;
      $("snapshot-button").disabled = view.busy;
    }
  });
  $("matrix-search").addEventListener("input", function (e) {
    view.matrixQuery = e.target.value; view.matrixPage = 0; renderMatrix();
  });
  $("matrix-mode").addEventListener("click", function (e) {
    var b = e.target.closest("[data-mode]");
    if (!b) return;
    view.matrixMode = b.dataset.mode;
    document.querySelectorAll("[data-mode]").forEach(function (el) {
      var active = el === b; el.classList.toggle("selected", active); el.setAttribute("aria-pressed", String(active));
    });
    renderMatrix();
  });
  $("matrix-prev").addEventListener("click", function () { view.matrixPage = Math.max(0, view.matrixPage - 1); renderMatrix(); });
  $("matrix-next").addEventListener("click", function () { view.matrixPage++; renderMatrix(); });
  $("matrix-body").addEventListener("click", function (e) {
    var b = e.target.closest("[data-matrix-job]");
    if (b) openDetail(Number(b.dataset.matrixJob), b);
  });
  $("verification-prev").addEventListener("click", function () {
    view.verificationPage = Math.max(0, view.verificationPage - 1); renderVerifications();
  });
  $("verification-next").addEventListener("click", function () {
    var pages = Math.ceil(arr(view.data && view.data.verifications).filter(function (v) { return v && typeof v === "object"; }).length / VERIFICATION_SIZE);
    view.verificationPage = Math.min(Math.max(0, pages - 1), view.verificationPage + 1); renderVerifications();
  });
  $("control-assist-prev").addEventListener("click", function () {
    view.controlAssistPage = Math.max(0, view.controlAssistPage - 1); renderControlAssist();
  });
  $("control-assist-next").addEventListener("click", function () {
    var list = arr(view.data && view.data.control_assist && view.data.control_assist.details).filter(function (d) {
      return d && typeof d === "object" && !Array.isArray(d);
    });
    var pages = Math.max(1, Math.ceil(list.length / CONTROL_ASSIST_SIZE));
    view.controlAssistPage = Math.min(pages - 1, view.controlAssistPage + 1); renderControlAssist();
  });
  $("attention-list").addEventListener("click", function (e) {
    var b = e.target.closest("[data-attention]");
    if (!b) return;
    var g = view.attention[Number(b.dataset.attention)];
    if (!g) return;
    clearFilters(); view.status = g.status;
    if (g.reason !== statusLabel(g.status)) { view.query = g.reason; $("job-search").value = g.reason; }
    renderJobs(); $("jobs").scrollIntoView({behavior: "smooth"});
  });
  $("job-search").addEventListener("input", function (e) { view.query = e.target.value; view.page = 0; renderJobs(); });
  [["domain-filter", "domain"], ["brand-filter", "brand"], ["status-filter", "status"]].forEach(function (pair) {
    $(pair[0]).addEventListener("change", function (e) {
      view[pair[1]] = e.target.value; view.page = 0;
      if (pair[1] === "status") view.quick = "all";
      renderJobs();
    });
  });
  $("quick-filters").addEventListener("click", function (e) {
    var b = e.target.closest("[data-quick]");
    if (!b) return;
    view.quick = b.dataset.quick; view.status = ""; view.page = 0; renderJobs();
  });
  $("clear-filters").addEventListener("click", function () { clearFilters(); renderJobs(); });
  $("jobs-prev").addEventListener("click", function () { view.page = Math.max(0, view.page - 1); renderJobs(); });
  $("jobs-next").addEventListener("click", function () { view.page++; renderJobs(); });
  $("jobs-body").addEventListener("click", function (e) {
    var b = e.target.closest("[data-job-index]");
    if (b) openDetail(Number(b.dataset.jobIndex), b);
  });
  $("close-detail").addEventListener("click", function () { $("detail-dialog").close(); });
  $("detail-dialog").addEventListener("click", function (e) {
    if (e.target === $("detail-dialog")) {
      var r = e.target.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right) e.target.close();
    }
  });
  $("detail-dialog").addEventListener("close", function () {
    if (view.detailTrigger && view.detailTrigger.isConnected) view.detailTrigger.focus();
    view.detailKey = null; view.detailTrigger = null;
  });
  var navSections = ["overview", "matrix", "jobs", "review"];
  var navTick = false;
  function updateNav() {
    var active = "overview";
    navSections.forEach(function (id) { if ($(id).getBoundingClientRect().top <= 140) active = id; });
    document.querySelectorAll(".nav-link").forEach(function (a) { a.classList.toggle("current", a.getAttribute("href") === "#" + active); });
    navTick = false;
  }
  window.addEventListener("scroll", function () {
    if (!navTick) { navTick = true; window.requestAnimationFrame(updateNav); }
  }, {passive: true});
  if (view.snapshot) {
    $("pause-button").hidden = true;
    $("snapshot-button").hidden = true;
    $("connection").classList.add("snapshot");
    $("connection").querySelector("span").textContent = "离线快照";
    var snapshot = window.SPD_SNAPSHOT;
    if (snapshot && typeof snapshot === "object" && snapshot.batch) {
      view.data = snapshot;
      renderAll();
      setError("");
    } else {
      setError("快照格式异常，无法显示批次。");
    }
  } else {
    refresh();
    window.setInterval(refresh, 10000);
  }
}());
