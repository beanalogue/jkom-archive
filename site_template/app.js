/* 대한한의학회지 구논문 디지털 아카이브 — 정적 SPA (해시 라우팅, 프레임워크 없음)
   S&R Lab Editorial Archive · Noto Serif KR + Pretendard
   포함: 연대/권호 히트맵(타일 지도) · 연대별 섹션 + 뷰 토글(카드형/목차형) · 핵심 지표 시각화 스트립 */
(function () {
  "use strict";

  var app = document.getElementById("app");
  var PAGE_SIZE = 30;
  var state = {
    index: null,
    filter: { year: "", issue: "", q: "", decade: "" },
    mode: "all",
    sort: "year_asc",
    view: "cards",
    visibleLimit: PAGE_SIZE,
    articleId: null,
    activeTab: "original",
    compare: false
  };
  var articleCache = {};
  var toastTimer = null;
  var heatTipEl = null;

  var BASE_TITLE = "대한한의학회지 구논문 디지털 아카이브 · JKOM Archive · S&R Lab";
  var MONTHS = {
    Jan: 1, Feb: 2, Mar: 3, Apr: 4, May: 5, Jun: 6,
    Jul: 7, Aug: 8, Sep: 9, Oct: 10, Nov: 11, Dec: 12
  };
  var VOICE_LABELS = {
    "ko-KR-HyunsuMultilingualNeural": "Hyunsu (한국어)",
    "ko-KR-SunHiNeural": "SunHi (여성)",
    "ko-KR-InJoonNeural": "InJoon (남성)"
  };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmtDuration(sec) {
    if (sec == null || isNaN(sec)) return "";
    var total = Math.round(Number(sec));
    var m = Math.floor(total / 60);
    var s = total % 60;
    return m + "분 " + String(s).padStart(2, "0") + "초";
  }

  function fmtClock(sec) {
    var total = isFinite(sec) ? Math.floor(Number(sec)) : 0;
    if (total < 0) total = 0;
    var m = Math.floor(total / 60);
    var s = total % 60;
    return m + ":" + String(s).padStart(2, "0");
  }

  function fmtStamp(iso) {
    var m = String(iso || "").match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/);
    return m ? m[1] + " " + m[2] + " KST" : String(iso || "");
  }

  function monthKo(monthStr, fallbackYear) {
    var str = String(monthStr || "");
    var m = str.match(/^([A-Za-z]{3})\s+(\d{4})$/);
    if (m && MONTHS[m[1]]) return m[2] + "년 " + MONTHS[m[1]] + "월";
    if (fallbackYear) return fallbackYear + "년";
    return str;
  }

  function decadeOf(year) { return Math.floor(Number(year) / 10) * 10; }
  function decadeKey(year) { return decadeOf(year) + "s"; }
  function decadeKo(d) { return d + "년대"; }

  /* ------------------------------ search helpers ------------------------------ */
  // 다중 토큰 AND 검색 · 가중치(제목 5 · 지은이 3 · 서지 2 · 요약 2 · id 1) · 한자/전각 정규화
  function normText(s) {
    return String(s == null ? "" : s).normalize("NFKC").toLowerCase()
      .replace(/[\s\u00b7,.;:!?'"`~()\[\]{}<>\/\\_\-\u2013\u2014+]+/g, " ").trim();
  }

  function searchTokens() {
    var q = normText(state.filter.q);
    return q ? q.split(" ").filter(Boolean) : [];
  }

  function buildSearchFields(a) {
    a._s = {
      title: normText([a.title, a.title_hanja, a.podcast_title, a.blog_title].join(" ")),
      authors: normText(a.authors),
      summary: normText(a.summary),
      meta: normText([a.year + "년", a.volume + "권", a.issue + "호", "게재번호 " + a.number, a.number, a.issue_month].join(" ")),
      id: normText(a.id)
    };
  }

  function scoreArticle(a, tokens) {
    if (!tokens.length) return 0;
    var s = a._s, total = 0;
    for (var i = 0; i < tokens.length; i++) {
      var t = tokens[i], sc = 0;
      if (s.title.indexOf(t) !== -1) sc += 5;
      if (s.authors.indexOf(t) !== -1) sc += 3;
      if (s.meta.indexOf(t) !== -1) sc += 2;
      if (s.summary.indexOf(t) !== -1) sc += 2;
      if (!sc && s.id.indexOf(t) !== -1) sc += 1;
      if (!sc) return -1;
      total += sc;
    }
    return total;
  }

  function verdictOf(a) {
    return String(a.verdict || a.quality_gate_verdict || a.qa_verdict || "").trim().toUpperCase();
  }
  function isPass(a) { return verdictOf(a) === "PASS"; }
  function hasVerdictData() {
    return (state.index && state.index.articles || []).some(function (a) { return !!verdictOf(a); });
  }

  function escapeRegex(s) { return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }

  function highlight(text, tokens) {
    var s = String(text == null ? "" : text);
    if (!tokens || !tokens.length) return esc(s);
    var re = new RegExp("(" + tokens.map(escapeRegex).join("|") + ")", "gi");
    return s.split(re).map(function (part, i) {
      return i % 2 ? '<mark class="hl">' + esc(part) + "</mark>" : esc(part);
    }).join("");
  }

  // OCR/번역문은 줄바꿈이 많은데(한 줄=열/행 단위) 그대로 <p>로 나누면 페이지가 지나치게 길어진다.
  // 빈 줄이 있으면 그것을 문단 경계로, 없으면 줄을 이어 붙여 문장 단위로 ~320자씩 문단을 묶는다.
  function reflowParagraphs(text, target) {
    target = target || 320;
    var raw = String(text || "").replace(/\r/g, "");
    if (raw.indexOf("\n") === -1) return [raw.trim()];
    if (/\n\s*\n/.test(raw)) {
      return raw.split(/\n\s*\n/).map(function (s) {
        return s.replace(/\s*\n\s*/g, " ").replace(/[ \t]+/g, " ").trim();
      }).filter(Boolean);
    }
    var joined = raw.split(/\n+/).map(function (s) { return s.trim(); }).filter(Boolean).join(" ");
    var sents = joined.match(/[^.!?。]+[.!?。]+[\s"]*/g) || [joined];
    var paras = [], cur = "";
    sents.forEach(function (s) {
      if (cur && cur.length >= target * 0.6 && cur.length + s.length > target) {
        paras.push(cur.trim());
        cur = s;
      } else {
        cur += s;
      }
    });
    if (cur.trim()) paras.push(cur.trim());
    return paras;
  }

  function paragraphs(text) {
    var parts = reflowParagraphs(text);
    if (!parts.length) return '<p class="muted">내용이 비어 있습니다.</p>';
    return parts.map(function (t) { return "<p>" + esc(t) + "</p>"; }).join("");
  }

  function issueIdOf(a) {
    return a.year + "_" + a.volume + "_" + a.issue;
  }

  function statusKo(s) {
    return s === "done" ? "완료" : s === "in_progress" ? "진행" : "대기";
  }

  function voiceLabel(voice) {
    return VOICE_LABELS[voice] || voice || "";
  }

  function issueLabel(i) {
    return i.year + "년 " + i.volume + "권 " + i.issue + "호";
  }

  /* ------------------------------ data ------------------------------ */
  function loadIndex() {
    return fetch("data/index.json", { cache: "no-store" }).then(function (r) {
      if (!r.ok) throw new Error("index.json 을 불러오지 못했습니다 (" + r.status + ")");
      return r.json();
    });
  }

  function loadArticle(id) {
    if (articleCache[id]) return Promise.resolve(articleCache[id]);
    return fetch("data/articles/" + encodeURIComponent(id) + ".json", { cache: "no-store" }).then(function (r) {
      if (!r.ok) throw new Error("논문 데이터를 불러오지 못했습니다 (" + r.status + ")");
      return r.json();
    }).then(function (art) {
      articleCache[id] = art;
      return art;
    });
  }

  /* ------------------------------ toast / copy ------------------------------ */
  function toast(msg) {
    var el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("show"); }, 2200);
  }

  function legacyCopy(text) {
    return new Promise(function (resolve, reject) {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-1000px";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        var ok = document.execCommand("copy");
        document.body.removeChild(ta);
        if (ok) resolve(); else reject(new Error("copy failed"));
      } catch (e) { reject(e); }
    });
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).catch(function () { return legacyCopy(text); });
    }
    return legacyCopy(text);
  }

  function pageBaseUrl() {
    return location.href.split("#")[0];
  }

  function basePath() {
    return location.origin + location.pathname;
  }

  function articleShareUrl(id) {
    return basePath() + "#/article/" + encodeURIComponent(id);
  }

  function copyAndToast(text, okMsg) {
    copyText(text).then(function () { toast(okMsg || "복사했습니다."); })
      .catch(function () { toast("복사가 되지 않았습니다. 주소창의 주소를 직접 복사해 주세요."); });
  }

  /* ------------------------------ NLM (Vancouver) citation ------------------------------ */
  // 지면 쪽수: article.pages 는 원문 PDF 쪽수(개수)이고, 실제 인용에 쓰는 지면 쪽번호는
  // OCR footer(예: '( 4 )', '- 28 -')에 있다. 모든 쪽의 footer 가 숫자 하나씩으로 읽히고
  // 1씩 이어질 때만 쪽 범위를 쓰고, 아니면 쪽 표기를 생략한다(지어내지 않는다).
  function nlmPages(art) {
    var a = art.article || {};
    var n = Number(a.pages) || 0;
    if (n < 1) return "";
    var byPage = {};
    (art.elements || []).forEach(function (e) {
      if (!e || e.category !== "footer") return;
      var t = String(e.text || "").replace(/\s+/g, "").replace(/[–—−]/g, "-");
      var m = t.match(/^[(\[]?-?(\d+)-?[)\]]?$/);
      if (!m) return;
      var p = Number(e.page);
      (byPage[p] = byPage[p] || {})[m[1]] = true;
    });
    var vals = [];
    for (var i = 1; i <= n; i++) {
      var keys = byPage[i] ? Object.keys(byPage[i]) : [];
      if (keys.length !== 1) return "";
      vals.push(Number(keys[0]));
    }
    for (var j = 1; j < vals.length; j++) {
      if (vals[j] !== vals[j - 1] + 1) return "";
    }
    return vals.length === 1 ? String(vals[0]) : vals[0] + "-" + vals[vals.length - 1];
  }

  // "孟 華 燮" 처럼 한자 한 글자씩 띄어 쓴 이름은 붙이고, "(卷 頭 言)" 같은 항목 표제는 저자로 쓰지 않는다.
  function nlmAuthors(raw) {
    var s = String(raw == null ? "" : raw).replace(/\s+/g, " ").trim();
    if (!s || /^\(.*\)$/.test(s)) return "";
    var list = s.split(/\s*,\s*/).filter(Boolean).map(function (name) {
      var parts = name.split(" ");
      var cjk = /^[\u3400-\u9FFF\uF900-\uFAFF?]$/;
      if (parts.length > 1 && parts.every(function (p) { return cjk.test(p); })) return parts.join("");
      return name;
    });
    if (list.length > 6) list = list.slice(0, 6).concat(["et al."]);
    return list.join(", ");
  }

  function nlmCitation(art) {
    var a = art.article || {};
    var title = String(a.title || "").trim();
    if (!title) return "";
    var authors = nlmAuthors(a.authors);
    var journal = String(a.journal || "대한한의학회지").trim();
    var loc = "";
    if (a.year != null && a.year !== "") loc += String(a.year);
    if (a.volume != null && a.volume !== "") loc += (loc ? ";" : "") + a.volume;
    if (a.issue != null && a.issue !== "") loc += "(" + a.issue + ")";
    var pg = nlmPages(art);
    if (pg) loc += ":" + pg;
    if (loc) loc += ".";
    function dot(s) { return /[.?!]$/.test(s) ? s : s + "."; }
    var parts = [];
    if (authors) parts.push(dot(authors));
    parts.push(dot(title));
    parts.push(journal + " [인터넷].");
    if (loc) parts.push(loc);
    // 인용 URL 은 공식 학회지(jkom.org) 원고 페이지 우선 → 없으면 원문 PDF → 둘 다 없을 때만 이 아카이브 주소
    var url = String(a.article_url || "").trim() || String(a.pdf_url || "").trim() ||
      articleShareUrl(a.id || state.articleId || "");
    parts.push("Available from: " + url);
    return parts.join(" ");
  }

  /* ------------------------------ heatmap tooltip ------------------------------ */
  function ensureHeatTip() {
    if (heatTipEl) return heatTipEl;
    heatTipEl = document.createElement("div");
    heatTipEl.id = "heat-tip";
    heatTipEl.className = "heat-tip";
    heatTipEl.setAttribute("role", "tooltip");
    heatTipEl.hidden = true;
    document.body.appendChild(heatTipEl);
    return heatTipEl;
  }

  function showHeatTip(tile) {
    var tip = ensureHeatTip();
    var text = tile.getAttribute("data-tip") || tile.getAttribute("title") || "";
    if (!text) return;
    tip.textContent = text;
    tip.hidden = false;
    var r = tile.getBoundingClientRect();
    var tw = tip.offsetWidth, th = tip.offsetHeight;
    var left = r.left + r.width / 2 - tw / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tw - 8));
    var top = r.top - th - 8;
    if (top < 8) top = r.bottom + 8;
    tip.style.left = Math.round(left) + "px";
    tip.style.top = Math.round(top) + "px";
  }

  function hideHeatTip() {
    if (heatTipEl) heatTipEl.hidden = true;
  }

  /* ------------------------------ URL state sync ------------------------------ */
  // ?q=&decade=&year=&issue=&mode=&sort=&view= — 공유하면 같은 검색·필터 화면이 열린다.
  function readUrlState() {
    var p = new URLSearchParams(location.search || "");
    var f = state.filter;
    f.q = p.get("q") || "";
    var dec = p.get("decade") || "";
    f.decade = /^\d{4}s$/.test(dec) ? dec : "";
    var year = p.get("year") || "";
    f.year = /^\d{4}$/.test(year) ? year : "";
    var issue = p.get("issue") || "";
    f.issue = /^\d{4}_\d+_\d+$/.test(issue) ? issue : "";
    if (f.issue && !f.year) {
      var m = f.issue.match(/^(\d{4})_/);
      if (m) f.year = m[1];
    }
    if (f.decade) { f.year = ""; f.issue = ""; }
    var mode = p.get("mode") || "";
    state.mode = ["audio", "text", "review", "pass"].indexOf(mode) !== -1 ? mode : "all";
    if (state.mode === "pass" && !hasVerdictData()) state.mode = "all";
    var sort = p.get("sort") || "";
    if (sort === "year_desc" || sort === "relevance" || sort === "year_asc") state.sort = sort;
    else state.sort = f.q ? "relevance" : "year_asc";
    state.view = p.get("view") === "toc" ? "toc" : "cards";
  }

  function syncUrlState() {
    var f = state.filter;
    var p = new URLSearchParams();
    if (f.q) p.set("q", f.q);
    if (f.decade) p.set("decade", f.decade);
    if (f.year) p.set("year", f.year);
    if (f.issue) p.set("issue", f.issue);
    if (state.mode && state.mode !== "all") p.set("mode", state.mode);
    if (state.sort && state.sort !== "year_asc") p.set("sort", state.sort);
    if (state.view === "toc") p.set("view", "toc");
    var qs = p.toString();
    var url = (qs ? location.pathname + "?" + qs : location.pathname) + (location.hash || "");
    try { history.replaceState(null, "", url); } catch (e) { /* file:// 등에서는 무시 */ }
  }

  function hasActiveFilter() {
    var f = state.filter;
    return !!(f.q || f.decade || f.year || f.issue || state.mode !== "all");
  }

  function resetAllFilters() {
    state.filter.q = "";
    state.filter.decade = "";
    state.filter.year = "";
    state.filter.issue = "";
    state.mode = "all";
    state.sort = "year_asc";
    state.visibleLimit = PAGE_SIZE;
  }

  /* ------------------------------ router ------------------------------ */
  function route() {
    var h = location.hash || "#/home";
    var m = h.match(/^#\/article\/(.+)$/);
    if (m) return { name: "article", id: decodeURIComponent(m[1]) };
    return { name: "home" };
  }

  function render() {
    var r = route();
    if (r.name === "article") {
      state.articleId = r.id;
      renderArticle(r.id);
    } else {
      state.articleId = null;
      document.title = BASE_TITLE;
      renderHome();
    }
  }

  /* ------------------------------ home builders ------------------------------ */
  function issueStats(index) {
    var byIssue = {};
    (index.articles || []).forEach(function (a) {
      var id = issueIdOf(a);
      (byIssue[id] = byIssue[id] || []).push(a);
    });
    return byIssue;
  }

  function heatmapHtml(idx) {
    var issues = idx.issues || [];
    var byIssue = issueStats(idx);
    var decMap = {}, decOrder = [];
    issues.forEach(function (i) {
      var d = decadeOf(i.year);
      if (!decMap[d]) { decMap[d] = { decade: d, issues: [], vols: {}, volOrder: [] }; decOrder.push(d); }
      decMap[d].issues.push(i);
      var v = String(i.volume);
      if (!decMap[d].vols[v]) { decMap[d].vols[v] = []; decMap[d].volOrder.push(v); }
      decMap[d].vols[v].push(i);
    });

    return decOrder.map(function (d) {
      var block = decMap[d];
      var years = block.issues.map(function (i) { return i.year; });
      var y0 = Math.min.apply(null, years), y1 = Math.max.apply(null, years);
      var publicIssues = 0;
      block.issues.forEach(function (i) { if ((byIssue[i.id] || []).length) publicIssues++; });

      var volHtml = block.volOrder.map(function (v) {
        var tiles = block.vols[v].map(function (i) {
          var arts = byIssue[i.id] || [];
          var pub = Math.max(arts.length, i.articles_done || 0);
          var audioN = arts.filter(function (a) { return a.has_audio; }).length;
          var revN = arts.filter(function (a) { return (a.review_candidates_count || 0) > 0; }).length;
          var stateCls = i.status === "done" ? "is-done" : ((pub > 0 || i.status === "in_progress") ? "is-partial" : "is-todo");
          var cls = "chip heat-tile " + stateCls + " " + esc(i.status) +
            (audioN ? " has-audio" : "") + (revN ? " has-review" : "");
          var tip = issueLabel(i) + " · " + statusKo(i.status) +
            " · 공개 " + pub + (i.articles_total != null ? "/" + i.articles_total : "") + "편" +
            (audioN ? " · 오디오 " + audioN + "편" : "") +
            (revN ? " · 검수 메모 " + revN + "편" : "");
          return '<button type="button" class="' + cls + '" data-issue="' + esc(i.id) + '" data-year="' + i.year +
            '" data-tip="' + esc(tip) + '" title="' + esc(tip) + '" aria-label="' + esc(tip) + ' — 눌러서 이 호 논문만 보기">' +
            i.issue + "</button>";
        }).join("");
        return '<div class="heat-vol"><span class="heat-vol-label">' + esc(v) + '권</span>' +
          '<div class="heat-vol-tiles">' + tiles + "</div></div>";
      }).join("");

      return '<div class="heat-decade" data-decade="' + d + '">' +
        '<div class="heat-decade-label"><strong>' + d + 's</strong><span>' + block.issues.length + '호 · ' + y0 +
          (y1 !== y0 ? "–" + y1 : "") + '</span><em>공개 ' + publicIssues + '호</em></div>' +
        '<div class="heat-decade-body">' + volHtml + "</div>" +
      "</div>";
    }).join("");
  }

  function vizStripHtml(idx) {
    var p = idx.progress;
    var articles = idx.articles || [];
    var issues = idx.issues || [];
    var byIssue = issueStats(idx);
    var coveredIssueIds = {};
    articles.forEach(function (a) { coveredIssueIds[issueIdOf(a)] = true; });
    var covered = Object.keys(coveredIssueIds).length;
    var totalIssues = p.total_issues || issues.length || 1;
    var coveredPct = covered / totalIssues * 100;
    var audioArticles = articles.filter(function (a) { return a.has_audio && a.audio; });
    var narrationSec = 0, dialogueSec = 0;
    audioArticles.forEach(function (a) {
      narrationSec += Number(a.audio.narration_sec) || 0;
      dialogueSec += Number(a.audio.dialogue_sec) || 0;
    });
    var audioTotal = narrationSec + dialogueSec;

    // 연대별 공개 편수 (실제 articles 기준 자동 계산)
    var decades = [];
    (idx.years || []).forEach(function (y) {
      var d = decadeOf(y);
      if (decades.indexOf(d) === -1) decades.push(d);
    });
    decades.sort(function (a, b) { return a - b; });
    var counts = decades.map(function (d) {
      return articles.filter(function (a) { return decadeOf(a.year) === d; }).length;
    });
    var maxCount = Math.max.apply(null, counts.concat([1]));
    var W = 420, H = 118, padX = 8, top = 22, base = H - 28;
    var slot = (W - padX * 2) / Math.max(decades.length, 1);
    var bw = Math.min(30, slot * 0.54);
    var bars = decades.map(function (d, i) {
      var c = counts[i];
      var h = c > 0 ? Math.max(10, Math.round((c / maxCount) * (base - top))) : 2;
      var x = padX + slot * i + (slot - bw) / 2;
      var y = base - h;
      var fill = c > 0 ? "#0F766E" : "#DCD2BE";
      var label = '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (base + 17) + '" text-anchor="middle" font-size="10.5" font-weight="600" fill="#7a7062">' + d + 's</text>';
      var val = c > 0 ? '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (y - 6) + '" text-anchor="middle" font-size="11.5" font-weight="700" fill="#0b564f">' + c + '편</text>' : "";
      return '<rect x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + h +
        '" rx="4" fill="' + fill + '"></rect>' + val + label;
    }).join("");
    var chartLabel = "연대별 공개 편수 — " + decades.map(function (d, i) { return d + "년대 " + counts[i] + "편"; }).join(", ");
    var barsSvg = '<svg class="viz-bars-svg" viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="xMidYMid meet" role="img" aria-label="' +
      esc(chartLabel) + '"><title>' + esc(chartLabel) + "</title>" +
      '<line x1="' + padX + '" y1="' + base + '" x2="' + (W - padX) + '" y2="' + base + '" stroke="#cfc4ad" stroke-width="1"></line>' +
      bars + "</svg>";

    var nPct = audioTotal ? (narrationSec / audioTotal * 100) : 50;
    var audioBar = '<div class="viz-audio-bar" role="img" aria-label="1인 해설 ' + esc(fmtDuration(narrationSec)) +
      ', 2인 대담 ' + esc(fmtDuration(dialogueSec)) + '">' +
      '<span class="va-narration" style="width:' + nPct.toFixed(1) + '%"></span>' +
      '<span class="va-dialogue" style="width:' + (100 - nPct).toFixed(1) + '%"></span></div>';

    return '<section class="viz-strip" aria-label="핵심 지표 시각화">' +
      '<article class="viz-card">' +
        '<div class="viz-label">전체 진행률</div>' +
        '<div class="viz-value">공개 <strong>' + articles.length + '</strong>편</div>' +
        '<div class="viz-sub">' + totalIssues + '호 중 <strong>' + covered + '호</strong> 수록 · ' + coveredPct.toFixed(1) + '%</div>' +
        '<div class="viz-progress" role="img" aria-label="' + totalIssues + '호 중 ' + covered + '호 수록"><span style="width:' +
          Math.max(coveredPct, covered > 0 ? 1.2 : 0).toFixed(2) + '%"></span></div>' +
        '<div class="viz-foot">완료 ' + p.issues_done + '호 · 진행 ' + p.issues_in_progress + '호 · 대기 ' + p.issues_todo + '호</div>' +
      '</article>' +
      '<article class="viz-card">' +
        '<div class="viz-label">연대별 공개 편수</div>' +
        barsSvg +
      '</article>' +
      '<article class="viz-card">' +
        '<div class="viz-label">총 오디오 재생 시간</div>' +
        '<div class="viz-value">' + esc(fmtDuration(audioTotal)) + '<small> · 오디오 ' + audioArticles.length + '편</small></div>' +
        audioBar +
        '<div class="viz-audio-legend"><span><i class="va-dot va-n"></i>1인 해설 <b>' + esc(fmtDuration(narrationSec)) + '</b></span>' +
          '<span><i class="va-dot va-d"></i>2인 대담 <b>' + esc(fmtDuration(dialogueSec)) + '</b></span></div>' +
      '</article>' +
    '</section>';
  }

  function quickFilters(idx) {
    var arts = idx.articles || [];
    var defs = [
      { key: "all", kind: "mode", label: "전체", count: arts.length },
      { key: "audio", kind: "mode", label: "▶ 오디오 완비", count: arts.filter(function (a) { return a.has_audio; }).length },
      { key: "text", kind: "mode", label: "텍스트 전용", count: arts.filter(function (a) { return !a.has_audio; }).length },
      { key: "review", kind: "mode", label: "검수 메모 있음", count: arts.filter(function (a) { return (a.review_candidates_count || 0) > 0; }).length }
    ];
    if (hasVerdictData()) {
      defs.push({ key: "pass", kind: "mode", label: "검수 통과(PASS)만", count: arts.filter(isPass).length });
    }
    var decCount = {};
    arts.forEach(function (a) { var k = decadeKey(a.year); decCount[k] = (decCount[k] || 0) + 1; });
    Object.keys(decCount).sort(function (a, b) { return parseInt(a, 10) - parseInt(b, 10); }).forEach(function (k) {
      defs.push({ key: k, kind: "decade", label: k, count: decCount[k] });
    });
    return defs;
  }

  /* ------------------------------ home ------------------------------ */
  function renderHome() {
    var idx = state.index;
    var p = idx.progress;
    var issues = idx.issues || [];
    var articles = idx.articles || [];
    var first = issues[0];
    var last = issues[issues.length - 1];
    var pct = p.total_issues ? (p.issues_in_progress / p.total_issues * 100) : 0;
    var years = idx.years || [];
    var audioCount = articles.filter(function (a) { return a.has_audio; }).length;
    var yearsRange = (years.length ? years[0] + "–" + years[years.length - 1] : "");
    var latestAudio = articles.filter(function (a) { return a.has_audio; })[0] || articles[0];

    var dashHtml =
      '<div class="stat-grid">' +
        '<div class="stat-card"><div class="label">총 권호</div><div class="value">' + p.total_issues + '<small>호</small></div>' +
          '<div class="sub">' + (first ? issueLabel(first) : "") + ' – ' + (last ? issueLabel(last) : "") + '</div></div>' +
        '<div class="stat-card is-accent"><div class="label">완료</div><div class="value">' + p.issues_done + '<small>호</small></div>' +
          '<div class="sub">한 호의 전 논문 전산화</div></div>' +
        '<div class="stat-card is-progress"><div class="label">진행</div><div class="value">' + p.issues_in_progress + '<small>호</small></div>' +
          '<div class="sub">1편 이상 전산화</div></div>' +
        '<div class="stat-card"><div class="label">대기</div><div class="value">' + p.issues_todo + '<small>호</small></div>' +
          '<div class="sub">1963년 1권 1호부터 순차 처리</div></div>' +
        '<div class="stat-card"><div class="label">전산화 논문</div><div class="value">' + p.articles_total + '<small>편</small></div>' +
          '<div class="sub">음성 포함 ' + p.articles_done + '편 · 텍스트만 ' + p.articles_text_only + '편</div></div>' +
      '</div>' +
      '<div class="progress-panel">' +
        '<div class="caption"><span><strong>' + p.total_issues + '호</strong> 중 전산화 진행 <strong>' + p.issues_in_progress + '호</strong> (' + pct.toFixed(1) + '%)</span>' +
          '<span>완료 ' + p.issues_done + ' · 진행 ' + p.issues_in_progress + ' · 대기 ' + p.issues_todo + '</span></div>' +
        '<div class="pbar" role="img" aria-label="완료 ' + p.issues_done + '호, 진행 ' + p.issues_in_progress + '호, 대기 ' + p.issues_todo + '호">' +
          '<div class="seg-done" style="width:' + (p.issues_done / p.total_issues * 100) + '%"></div>' +
          '<div class="seg-prog" style="width:' + (p.issues_in_progress / p.total_issues * 100) + '%"></div>' +
        '</div>' +
        '<div class="pbar-legend">' +
          '<span><span class="dot dot-done"></span>완료 — 한 호의 전 논문 전산화</span>' +
          '<span><span class="dot dot-prog"></span>진행 — 1편 이상 전산화</span>' +
          '<span><span class="dot dot-todo"></span>대기</span>' +
        '</div>' +
      '</div>';

    var yearCounts = {};
    articles.forEach(function (a) { yearCounts[String(a.year)] = (yearCounts[String(a.year)] || 0) + 1; });
    var yearOptions = '<option value="">전체 연도</option>' + years.map(function (y) {
      var c = yearCounts[String(y)] || 0;
      return '<option value="' + y + '"' + (c ? '' : ' disabled') + '>' + y + '년' + (c ? ' (' + c + '편)' : ' · 준비 중') + "</option>";
    }).join("");

    var listenCta = latestAudio
      ? '<a class="btn btn-primary" id="cta-listen" href="#/article/' + encodeURIComponent(latestAudio.id) + '">▶ 최신 공개 논문 듣기</a>'
      : '<button type="button" class="btn btn-primary" data-scroll-to="articles">공개 논문 보기</button>';

    var quickHtml = quickFilters(idx).map(function (q) {
      var attr = q.kind === "decade" ? 'data-decade="' + esc(q.key) + '"' : 'data-mode="' + esc(q.key) + '"';
      return '<button type="button" class="qchip" ' + attr + ' aria-pressed="false">' + q.label +
        '<span class="qcount">' + q.count + "</span></button>";
    }).join("");

    app.innerHTML =
      '<section class="hero">' +
        '<div class="hero-grid">' +
          '<div class="hero-copy">' +
            '<p class="hero-kicker">JKOM Old Paper Digital Archive · 1963–</p>' +
            '<h1><span class="h1-sub">대한한의학회지 구논문</span><span class="h1-accent">디지털 아카이브</span></h1>' +
            '<p class="hero-en">Journal of Korean Medicine · 1963– Archive · OCR · Modern Korean · AI Audio</p>' +
            '<p class="lede">1963년 제1권 1호의 지면부터, 오래된 한의학 논문을 다시 읽을 수 있게 엮습니다. ' +
              '원문 복원, 현대어 번역, 핵심 요약, 1인 해설과 2인 라디오 대담까지 — 한 편씩 공개하는 디지털 아카이브.</p>' +
            '<div class="hero-cta">' +
              listenCta +
              '<button type="button" class="btn btn-outline" data-scroll-to="issues">전체 연대 둘러보기</button>' +
              '<a class="btn btn-text" href="https://beanalogue.com/" target="_blank" rel="noopener">연구실 소개 (S&amp;R Lab) ↗</a>' +
            '</div>' +
            '<p class="ai-badge">원문 판독·번역·음성은 AI 초안으로 검수 전입니다</p>' +
          '</div>' +
          '<aside class="hero-ledger" aria-label="실시간 아카이브 현황">' +
            '<div class="ledger-head">' +
              '<div><span class="ledger-tag">ARCHIVE LEDGER</span><h2 class="ledger-title">지금의 아카이브</h2></div>' +
              '<span class="seal-vertical" aria-hidden="true"><span>典</span><span>藏</span></span>' +
            '</div>' +
            '<dl class="ledger-list">' +
              '<div class="ledger-row"><dt>전체 권·호</dt><dd><strong>' + p.total_issues + '</strong>호 <span class="ledger-note">' + esc(yearsRange) + '</span></dd></div>' +
              '<div class="ledger-row"><dt>현재 공개 논문</dt><dd><strong>' + articles.length + '</strong>편 <span class="ledger-note">전산화 ' + p.articles_total + '편</span></dd></div>' +
              '<div class="ledger-row"><dt>1인 해설 · 2인 라디오 대담</dt><dd><strong>' + audioCount + '</strong>편 <span class="ledger-note">오디오 공개</span></dd></div>' +
              '<div class="ledger-row"><dt>원본 PDF</dt><dd><strong class="dd-link">jkom.org</strong> 연결 <span class="ledger-note">↗</span></dd></div>' +
            '</dl>' +
            '<div class="ledger-foot">완료 <b>' + p.issues_done + '</b>호 · 진행 <b>' + p.issues_in_progress + '</b>호 · 대기 <b>' + p.issues_todo + '</b>호 · 갱신 <span>' + esc(fmtStamp(idx.generated_at_kst)) + '</span></div>' +
          '</aside>' +
        '</div>' +
      '</section>' +

      vizStripHtml(idx) +

      '<section class="dashboard" aria-label="전체 호 전산화 현황">' +
        '<div class="dashboard-head"><h2>전체 호 전산화 현황</h2>' +
          '<span class="section-desc">완료 = 한 호의 전 논문 전산화 · 진행 = 1편 이상 전산화</span></div>' +
        dashHtml +
      '</section>' +

      '<section class="section" id="issues">' +
        '<div class="section-head">' +
          '<div class="section-title-group"><span class="section-no">01</span><h2>연대별 권·호 아카이브 지도</h2></div>' +
          '<div class="section-desc">타일 하나가 한 호 — 타일을 누르면 아래 논문 목록이 그 호로 걸러집니다.</div>' +
        '</div>' +
        '<div class="heatmap-panel">' +
          '<div class="heatmap-top">' +
            '<div class="heat-legend" aria-label="타일 범례">' +
              '<span class="hl"><i class="tile-done"></i>완료(전 논문)</span>' +
              '<span class="hl"><i class="tile-partial"></i>일부 공개</span>' +
              '<span class="hl"><i class="tile-todo"></i>대기</span>' +
              '<span class="hl"><i class="dot-audio"></i>오디오 포함</span>' +
              '<span class="hl"><i class="dot-review"></i>검수 메모</span>' +
            '</div>' +
            '<span class="heat-hint">1963년 1권 1호 → 2026년 · 전체 ' + p.total_issues + '호</span>' +
          '</div>' +
          '<div class="issue-chips heatmap" id="issue-chips">' + heatmapHtml(idx) + '</div>' +
        '</div>' +
      '</section>' +

      '<section class="section" id="articles">' +
        '<div class="section-head">' +
          '<div class="section-title-group"><span class="section-no">02</span><h2>공개 논문</h2></div>' +
          '<div class="section-desc">연대·권호·오디오로 좁히고, 제목·지은이·요약으로 찾아봅니다. 순차 처리되면 이 목록에 추가됩니다.</div>' +
        '</div>' +
        '<div class="list-toolbar">' +
          '<div class="quick-chips" id="quick-chips" role="group" aria-label="빠른 필터">' + quickHtml + '</div>' +
          '<div class="view-toggle" id="view-toggle" role="group" aria-label="보기 방식">' +
            '<button type="button" class="view-btn is-active" data-view="cards" aria-pressed="true">▦ 카드형</button>' +
            '<button type="button" class="view-btn" data-view="toc" aria-pressed="false">☰ 목차형</button>' +
          '</div>' +
        '</div>' +
        '<div class="filters">' +
          '<label class="field">연도 <select id="filter-year" aria-label="연도 필터">' + yearOptions + '</select></label>' +
          '<label class="field">권·호 <select id="filter-issue" aria-label="권호 필터" disabled><option value="">연도 선택 후</option></select></label>' +
          '<label class="field search"><input id="filter-q" type="search" placeholder="제목·지은이·요약·게재번호 검색 (예: 甘草, 1963)" aria-label="제목·지은이·요약·게재번호 검색" autocomplete="off" enterkeyhint="search"></label>' +
          '<label class="field">정렬 <select id="filter-sort" aria-label="정렬 기준">' +
            '<option value="relevance">관련도순</option>' +
            '<option value="year_asc">연도 오래된순</option>' +
            '<option value="year_desc">연도 최신순</option>' +
          '</select></label>' +
          '<button type="button" class="filter-reset" id="filter-reset" hidden>필터 초기화</button>' +
          '<span class="result-count" id="result-count" aria-live="polite"></span>' +
        '</div>' +
        '<p class="filter-hint">제목·한자 제목·지은이·현대어 요약·게재번호·연도를 함께 검색합니다 · <kbd>/</kbd> 키로 검색창에 바로 입력</p>' +
        '<div class="paper-list" id="paper-list"></div>' +
        '<div class="load-more-wrap" id="load-more-wrap"></div>' +
      '</section>';

    bindHomeEvents();
    syncQuickChips();
    syncViewToggle();
    syncFilterControls();
    applyFilters();
  }

  function bindHomeEvents() {
    var yearSel = document.getElementById("filter-year");
    var issueSel = document.getElementById("filter-issue");
    var sortSel = document.getElementById("filter-sort");
    var qInput = document.getElementById("filter-q");
    var resetBtn = document.getElementById("filter-reset");
    var chips = document.getElementById("issue-chips");
    var listEl = document.getElementById("paper-list");
    var quickEl = document.getElementById("quick-chips");
    var viewEl = document.getElementById("view-toggle");
    var moreWrap = document.getElementById("load-more-wrap");
    var qTimer = null;

    yearSel.addEventListener("change", function () {
      state.filter.year = yearSel.value;
      state.filter.issue = "";
      state.filter.decade = "";
      state.visibleLimit = PAGE_SIZE;
      syncQuickChips();
      populateIssueSelect();
      applyFilters();
    });
    issueSel.addEventListener("change", function () {
      state.filter.issue = issueSel.value;
      state.visibleLimit = PAGE_SIZE;
      applyFilters();
    });
    sortSel.addEventListener("change", function () {
      state.sort = sortSel.value;
      state.visibleLimit = PAGE_SIZE;
      applyFilters();
    });
    qInput.addEventListener("input", function () {
      if (qTimer) clearTimeout(qTimer);
      qTimer = setTimeout(function () {
        var next = qInput.value.trim();
        if (next === state.filter.q) return;
        state.filter.q = next;
        state.visibleLimit = PAGE_SIZE;
        // 검색어가 들어오면 관련도순으로, 지우면 연도순으로 되돌린다.
        if (next && state.sort === "year_asc") state.sort = "relevance";
        if (!next && state.sort === "relevance") state.sort = "year_asc";
        syncSortSelect();
        applyFilters();
      }, 150);
    });
    qInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && qInput.value) {
        ev.preventDefault();
        qInput.value = "";
        qInput.dispatchEvent(new Event("input"));
      }
    });
    resetBtn.addEventListener("click", function () {
      resetAllFilters();
      syncQuickChips();
      syncFilterControls();
      applyFilters();
      toast("검색·필터를 초기화했습니다.");
    });

    chips.addEventListener("click", function (ev) {
      var chip = ev.target.closest(".chip");
      if (!chip) return;
      var issueId = chip.getAttribute("data-issue");
      var issue = (state.index.issues || []).filter(function (i) { return i.id === issueId; })[0];
      if (!issue) return;
      state.mode = "all";
      state.filter.year = String(issue.year);
      state.filter.issue = issueId;
      state.filter.decade = "";
      state.filter.q = "";
      state.visibleLimit = PAGE_SIZE;
      syncQuickChips();
      syncFilterControls();
      applyFilters();
      hideHeatTip();
      var articlesEl = document.getElementById("articles");
      if (articlesEl) articlesEl.scrollIntoView({ behavior: "smooth", block: "start" });
    });

    // heatmap tooltip (마우스 오버 / 키보드 포커스)
    chips.addEventListener("mouseover", function (ev) {
      var t = ev.target.closest ? ev.target.closest(".heat-tile") : null;
      if (t) showHeatTip(t);
    });
    chips.addEventListener("mouseout", function (ev) {
      var t = ev.target.closest ? ev.target.closest(".heat-tile") : null;
      if (t) hideHeatTip();
    });
    chips.addEventListener("focusin", function (ev) {
      var t = ev.target.closest ? ev.target.closest(".heat-tile") : null;
      if (t) showHeatTip(t);
    });
    chips.addEventListener("focusout", function () { hideHeatTip(); });

    // 빠른 필터 칩 — 모드 칩(전체·오디오·텍스트·검수)과 연대 칩
    quickEl.addEventListener("click", function (ev) {
      var btn = ev.target.closest(".qchip");
      if (!btn) return;
      if (btn.hasAttribute("data-decade")) {
        var dec = btn.getAttribute("data-decade");
        state.filter.decade = state.filter.decade === dec ? "" : dec;
        if (state.filter.decade) { state.filter.year = ""; state.filter.issue = ""; }
        syncFilterControls();
      } else {
        state.mode = btn.getAttribute("data-mode") || "all";
      }
      state.visibleLimit = PAGE_SIZE;
      syncQuickChips();
      applyFilters();
    });

    // 카드형 / 목차형 보기 토글
    viewEl.addEventListener("click", function (ev) {
      var btn = ev.target.closest(".view-btn");
      if (!btn) return;
      state.view = btn.getAttribute("data-view") === "toc" ? "toc" : "cards";
      syncViewToggle();
      syncUrlState();
    });

    // 더 보기 (증분 렌더링)
    if (moreWrap) {
      moreWrap.addEventListener("click", function (ev) {
        if (!ev.target.closest("#load-more-btn")) return;
        state.visibleLimit += PAGE_SIZE;
        applyFilters();
      });
    }

    // 카드별 링크 복사 (위임)
    listEl.addEventListener("click", function (ev) {
      var btn = ev.target.closest(".card-share");
      if (!btn) return;
      ev.preventDefault();
      ev.stopPropagation();
      var id = btn.getAttribute("data-copy-id");
      copyAndToast(articleShareUrl(id), "논문 링크를 복사했습니다.");
    });
  }

  function syncQuickChips() {
    Array.prototype.forEach.call(document.querySelectorAll("#quick-chips .qchip"), function (b) {
      var on = b.hasAttribute("data-decade")
        ? state.filter.decade === b.getAttribute("data-decade")
        : state.mode === b.getAttribute("data-mode");
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function syncViewToggle() {
    Array.prototype.forEach.call(document.querySelectorAll("#view-toggle .view-btn"), function (b) {
      var on = b.getAttribute("data-view") === state.view;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var listEl = document.getElementById("paper-list");
    if (listEl) listEl.classList.toggle("view-toc", state.view === "toc");
  }

  function populateIssueSelect() {
    var issueSel = document.getElementById("filter-issue");
    var y = state.filter.year;
    if (!y) {
      issueSel.innerHTML = '<option value="">연도 선택 후</option>';
      issueSel.disabled = true;
      return;
    }
    var list = (state.index.issues || []).filter(function (i) { return String(i.year) === y; });
    issueSel.disabled = false;
    issueSel.innerHTML = '<option value="">전체 권·호</option>' + list.map(function (i) {
      var st = statusKo(i.status) + (i.articles_total != null ? " " + i.articles_done + "/" + i.articles_total + "편" : "");
      return '<option value="' + esc(i.id) + '">' + i.volume + "권 " + i.issue + "호 · " + esc(st) + "</option>";
    }).join("");
    issueSel.value = state.filter.issue || "";
  }

  function syncFilterControls() {
    var yearSel = document.getElementById("filter-year");
    var qInput = document.getElementById("filter-q");
    if (!yearSel) return;
    yearSel.value = state.filter.year;
    populateIssueSelect();
    qInput.value = state.filter.q;
    syncSortSelect();
  }

  function syncSortSelect() {
    var sortSel = document.getElementById("filter-sort");
    if (sortSel) sortSel.value = state.sort;
  }

  var SHARE_ICON = '<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.07 0l2.83-2.83a5 5 0 0 0-7.07-7.07L11.4 4.53"/><path d="M14 11a5 5 0 0 0-7.07 0L4.1 13.83a5 5 0 0 0 7.07 7.07l1.43-1.43"/></svg>';

  function paperCardHtml(a, tokens) {
    var badges = [];
    if (a.has_audio && a.audio) {
      badges.push('<span class="pill pill-audio"><span class="glyph" aria-hidden="true">▶</span>1인 해설 ' + esc(fmtDuration(a.audio.narration_sec)) + '</span>');
      badges.push('<span class="pill pill-audio is-alt"><span class="glyph" aria-hidden="true">▶</span>2인 대담 ' + esc(fmtDuration(a.audio.dialogue_sec)) + '</span>');
    } else {
      badges.push('<span class="pill pill-muted">텍스트 전산화 시범 · 음성 미생성</span>');
    }
    if (a.pages) badges.push('<span class="pill">' + esc(a.pages) + "쪽</span>");
    if (a.review_candidates_count) badges.push('<span class="pill pill-warn">검수 유의점 ' + esc(a.review_candidates_count) + "</span>");

    var meta = "대한한의학회지 · " + esc(monthKo(a.issue_month, a.year));
    var modern = a.blog_title ? '<p class="paper-subtitle">' + highlight(a.blog_title, tokens) + "</p>" : "";
    var hanja = (a.title_hanja && a.title_hanja !== a.title) ? '<p class="paper-subtitle">' + highlight(a.title_hanja, tokens) + "</p>" : "";

    return '<div class="paper-item">' +
      '<a class="paper-card" href="#/article/' + encodeURIComponent(a.id) + '" data-id="' + esc(a.id) + '">' +
        '<div class="paper-rail">' +
          '<span class="issue-year">' + esc(a.year) + '</span>' +
          '<span class="issue-vol">' + esc(a.volume) + "권 " + esc(a.issue) + "호</span>" +
          '<span class="paper-no">게재번호 ' + esc(a.number) + '</span>' +
        '</div>' +
        '<div class="paper-body">' +
          '<div class="paper-meta">' + meta + '</div>' +
          '<h3 class="paper-title">' + highlight(a.title, tokens) + '</h3>' +
          (modern || hanja) +
          '<div class="paper-authors"><span class="by">지은이</span>' + highlight(a.authors, tokens) + '</div>' +
          (a.summary ? '<p class="paper-summary">' + highlight(a.summary.replace(/\s+/g, " "), tokens) + '</p>' : '') +
          '<div class="paper-badges">' + badges.join("") + '</div>' +
          '<span class="paper-more">논문 읽고 듣기 <span aria-hidden="true">→</span></span>' +
        '</div>' +
      '</a>' +
      '<button type="button" class="card-share" data-copy-id="' + esc(a.id) + '" aria-label="' + esc(a.title) + ' 링크 복사" title="이 논문 링크 복사">' + SHARE_ICON + '</button>' +
      '</div>';
  }

  function filterArticles() {
    var idx = state.index;
    var f = state.filter;
    var tokens = searchTokens();
    var mode = state.mode;
    var out = [];
    (idx.articles || []).forEach(function (a, i) {
      if (f.decade && decadeKey(a.year) !== f.decade) return;
      if (f.year && String(a.year) !== f.year) return;
      if (f.issue && issueIdOf(a) !== f.issue) return;
      if (mode === "audio" && !a.has_audio) return;
      if (mode === "text" && a.has_audio) return;
      if (mode === "review" && !(a.review_candidates_count > 0)) return;
      if (mode === "pass" && !isPass(a)) return;
      var sc = scoreArticle(a, tokens);
      if (sc < 0) return;
      out.push({ a: a, sc: sc, i: i });
    });
    if (state.sort === "relevance" && tokens.length) {
      out.sort(function (x, y) { return y.sc - x.sc || x.i - y.i; });
    } else if (state.sort === "year_desc") {
      out.sort(function (x, y) {
        return (y.a.year - x.a.year) || (Number(y.a.volume) - Number(x.a.volume)) ||
          (Number(y.a.issue) - Number(x.a.issue)) || (Number(y.a.number) - Number(x.a.number));
      });
    }
    return out.map(function (o) { return o.a; });
  }

  function groupedListHtml(shown, full, tokens) {
    var idx = state.index;
    var issueMeta = {};
    (idx.issues || []).forEach(function (i) { issueMeta[i.id] = i; });
    var fullByDecade = {}, fullByIssue = {}, decIssues = {};
    (full || shown).forEach(function (a) {
      var d = decadeOf(a.year), iid = issueIdOf(a);
      fullByDecade[d] = (fullByDecade[d] || 0) + 1;
      fullByIssue[iid] = (fullByIssue[iid] || 0) + 1;
      (decIssues[d] = decIssues[d] || {})[iid] = true;
    });
    var decMap = {}, decOrder = [];
    shown.forEach(function (a) {
      var d = decadeOf(a.year);
      if (!decMap[d]) { decMap[d] = { decade: d, groups: {}, order: [] }; decOrder.push(d); }
      var iid = issueIdOf(a);
      if (!decMap[d].groups[iid]) { decMap[d].groups[iid] = []; decMap[d].order.push(iid); }
      decMap[d].groups[iid].push(a);
    });

    return decOrder.map(function (d) {
      var block = decMap[d];
      var years = block.order.map(function (iid) { var g = block.groups[iid]; return g[0].year; });
      var y0 = Math.min.apply(null, years), y1 = Math.max.apply(null, years);
      var issueCount = Object.keys(decIssues[d] || {}).length;
      var issuesHtml = block.order.map(function (iid) {
        var group = block.groups[iid];
        var first = group[0];
        var meta = issueMeta[iid] || {};
        var monthText = monthKo(first.issue_month, first.year);
        var totalTxt = meta.articles_total != null ? " / 전산화 " + (meta.articles_done || 0) + "/" + meta.articles_total + "편" : "";
        return '<section class="issue-group" data-issue="' + esc(iid) + '">' +
          '<header class="issue-group-head">' +
            '<div class="issue-group-title"><span class="ig-year">' + esc(first.year) + '</span>' +
              '<span class="ig-vol">' + esc(first.volume) + '권 ' + esc(first.issue) + '호</span></div>' +
            '<div class="issue-group-meta">' + esc(monthText) + ' · 공개 ' + (fullByIssue[iid] || group.length) + '편' + esc(totalTxt) + '</div>' +
          '</header>' +
          '<div class="paper-grid">' + group.map(function (a) { return paperCardHtml(a, tokens); }).join("") + '</div>' +
        '</section>';
      }).join("");

      return '<div class="decade-block" data-decade="' + d + '">' +
        '<header class="decade-head">' +
          '<div class="decade-title"><span class="decade-en">' + d + 's</span><h3>' + decadeKo(d) + '</h3></div>' +
          '<span class="decade-meta">' + y0 + (y1 !== y0 ? "–" + y1 : "") + ' · ' + issueCount + '개 호 · ' + (fullByDecade[d] || shown.length) + '편 공개</span>' +
        '</header>' +
        '<div class="issue-groups">' + issuesHtml + '</div>' +
      '</div>';
    }).join("");
  }

  function flatListHtml(shown, tokens) {
    return '<div class="search-flat">' +
      '<p class="search-flat-head"><strong>‘' + esc(state.filter.q) + '’</strong> 검색 결과 · 관련도순</p>' +
      '<div class="paper-grid">' + shown.map(function (a) { return paperCardHtml(a, tokens); }).join("") + '</div>' +
    '</div>';
  }

  function emptyMessage() {
    var f = state.filter;
    var q = f.q;
    var mode = state.mode;
    if (f.issue) {
      var iss = (state.index.issues || []).filter(function (i) { return i.id === f.issue; })[0];
      if (iss) {
        var prog = iss.articles_total != null ? " · 전산화 " + iss.articles_done + "/" + iss.articles_total + "편" : "";
        return "<strong>" + esc(issueLabel(iss)) + "에는 아직 연결된 전산화 논문이 없습니다.</strong>" +
          "상태: " + esc(statusKo(iss.status)) + esc(prog) + ". 제1권 1호부터 순차적으로 전산화하고 있습니다.";
      }
      return "<strong>선택한 호에는 아직 전산화 논문이 없습니다.</strong>";
    }
    if (q) return "<strong>‘" + esc(q) + "’에 맞는 논문이 없습니다.</strong>검색어를 줄이거나 필터를 초기화해 보세요.";
    if (mode === "audio") return "<strong>아직 오디오가 완비된 논문이 없습니다.</strong>1인 해설과 2인 대담 음성이 생성되면 이곳에 모입니다.";
    if (mode === "text") return "<strong>텍스트 전용 논문이 없습니다.</strong>다른 필터를 선택해 보세요.";
    if (mode === "review") return "<strong>검수 메모가 등록된 논문이 없습니다.</strong>";
    if (mode === "pass") return "<strong>검수 통과(PASS) 논문이 없습니다.</strong>";
    if (f.decade) return "<strong>" + esc(f.decade) + "에는 아직 공개된 논문이 없습니다.</strong>제1권 1호부터 순차적으로 전산화하고 있습니다.";
    return "<strong>조건에 맞는 전산화 논문이 없습니다.</strong>";
  }

  function applyFilters() {
    var idx = state.index;
    var list = filterArticles();
    var tokens = searchTokens();
    var total = (idx.articles || []).length;
    var limit = Math.min(state.visibleLimit, list.length);
    var shown = list.slice(0, limit);
    var flat = state.sort === "relevance" && tokens.length > 0;

    var countEl = document.getElementById("result-count");
    var listEl = document.getElementById("paper-list");
    var resetBtn = document.getElementById("filter-reset");
    if (countEl) countEl.textContent = list.length + "편 표시 / 전체 " + total + "편";
    if (resetBtn) resetBtn.hidden = !hasActiveFilter();

    if (!list.length) {
      listEl.innerHTML = '<div class="empty-state">' + emptyMessage() + "</div>";
    } else if (flat) {
      listEl.innerHTML = flatListHtml(shown, tokens);
    } else {
      listEl.innerHTML = groupedListHtml(shown, list, tokens);
    }
    if (listEl) listEl.classList.toggle("view-toc", state.view === "toc");

    var moreWrap = document.getElementById("load-more-wrap");
    if (moreWrap) {
      var remain = list.length - limit;
      moreWrap.innerHTML = remain > 0
        ? '<button type="button" class="load-more-btn" id="load-more-btn">더 보기 · 남은 ' + remain + '편</button>'
        : "";
    }

    // 활성 타일 표시
    var chips = document.querySelectorAll("#issue-chips .chip");
    Array.prototype.forEach.call(chips, function (c) {
      if (state.filter.issue && c.getAttribute("data-issue") === state.filter.issue) c.classList.add("active");
      else c.classList.remove("active");
    });

    syncUrlState();
  }

  /* ------------------------------ detail ------------------------------ */
  function renderArticle(id) {
    app.innerHTML = '<p class="loading">논문 불러오는 중…</p>';
    loadArticle(id).then(function (art) {
      if (state.articleId !== id) return; // 라우트가 바뀌었으면 무시
      drawArticle(art);
    }).catch(function (err) {
      app.innerHTML = '<a class="back-link" href="#/home">← 목록으로</a>' +
        '<div class="empty-state"><strong>논문을 찾을 수 없습니다.</strong>' + esc(err.message) + "</div>";
    });
  }

  function playerHtml(kind, opts) {
    var isDialogue = kind === "dialogue";
    var id = "audio-" + kind;
    var title = isDialogue ? "팟캐스트" : "나레이션";
    var sub = isDialogue ? "두 명의 목소리로 주고받는 라디오 대담" : "한 명의 목소리로 차분히 듣는 해설";
    var tag = isDialogue ? "2인 라디오 대담" : "1인 해설";
    var durText = fmtClock(opts.durationSec || 0);
    var rates = [1, 1.25, 1.5, 2];
    var speedHtml = rates.map(function (r) {
      var label = r === 1 ? "1.0×" : (r === 1.25 ? "1.25×" : (r === 1.5 ? "1.5×" : "2.0×"));
      return '<button type="button" data-rate="' + r + '"' + (r === 1 ? ' class="is-active"' : '') + ' aria-label="재생 속도 ' + label + '">' + label + '</button>';
    }).join("");

    return '<div class="audio-card' + (isDialogue ? " is-dialogue" : "") + '" data-audio-card="' + kind + '">' +
      '<div class="audio-head">' +
        '<div class="audio-tag-row"><span class="audio-tag' + (isDialogue ? " is-alt" : "") + '">' + tag + '</span>' +
          (isDialogue && opts.podcastTitle ? '<span class="podcast-title">“' + esc(opts.podcastTitle) + '”</span>' : '') + '</div>' +
        '<h2>' + title + '<small>' + sub + '</small></h2>' +
      '</div>' +
      '<div class="player" data-player="' + kind + '">' +
        '<audio id="' + id + '" preload="metadata" src="data/' + esc(opts.file) + '"></audio>' +
        '<button type="button" class="player-play" data-player-play="' + kind + '" aria-label="' + esc(tag + " " + title) + ' 재생">' +
          '<svg class="icon-play" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="currentColor"><path d="M8 5.5v13a1 1 0 0 0 1.54.84l10-6.5a1 1 0 0 0 0-1.68l-10-6.5A1 1 0 0 0 8 5.5Z"/></svg>' +
          '<svg class="icon-pause" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1.2"/><rect x="14" y="5" width="4" height="14" rx="1.2"/></svg>' +
        '</button>' +
        '<div class="player-main">' +
          '<div class="player-row"><span class="player-kicker">' + (isDialogue ? "2인 대담" : "1인 해설") + '</span>' +
            '<span class="player-time"><span class="t-cur">0:00</span> / <span class="t-dur">' + durText + '</span></span></div>' +
          '<input type="range" class="player-seek" min="0" max="1000" step="1" value="0" aria-label="' + esc(tag + " " + title) + ' 재생 위치">' +
          '<div class="player-foot">' +
            '<span class="player-voice">' + esc(opts.voiceLine) + '</span>' +
            '<span class="player-speed" role="group" aria-label="재생 속도">' + speedHtml + '</span>' +
          '</div>' +
        '</div>' +
        '<div class="player-pulse" aria-hidden="true"><span></span><span></span><span></span><span></span><span></span></div>' +
      '</div>' +
      '<p class="audio-meta">' + opts.metaLine + '</p>' +
      '<button type="button" class="script-toggle" data-script="' + kind + '" aria-expanded="false" aria-controls="script-' + kind + '">대본 보기 ▾</button>' +
      '<div class="script-panel" id="script-' + kind + '" hidden>' + opts.scriptHtml + '</div>' +
    '</div>';
  }

  function dialogueTurnsHtml(turns) {
    if (!turns || !turns.length) return '<p class="muted">대본이 비어 있습니다.</p>';
    return turns.map(function (t) {
      var isA = t.speaker === "진행자";
      return '<div class="turn"><span class="speaker ' + (isA ? "speaker-a" : "speaker-b") + '">' +
        esc(t.speaker) + "</span><p>" + esc(t.text) + "</p></div>";
    }).join("");
  }

  function drawArticle(art) {
    var a = art.article || {};
    var scripts = art.scripts || {};
    var audio = art.audio || {};
    var rc = art.review_candidates || [];
    var hasAudio = !!(audio.narration && audio.narration.file && audio.dialogue && audio.dialogue.file);
    var modernTitle = (art.blog && art.blog.title) || "";
    var hanjaTitle = (a.title_hanja && a.title_hanja !== a.title) ? a.title_hanja : "";
    var citation = nlmCitation(art);

    document.title = (a.title ? a.title + " · " : "") + "대한한의학회지 구논문 디지털 아카이브";

    var eyebrow = "대한한의학회지 " + a.volume + "권 " + a.issue + "호 · " + monthKo(a.issue_month, a.year) +
      " · 게재번호 " + esc(a.number) + (a.pages ? " · 원문 " + esc(a.pages) + "쪽" : "");

    var actions = "";
    if (a.pdf_url) {
      actions += '<a class="btn btn-primary" href="' + esc(a.pdf_url) + '" target="_blank" rel="noopener">jkom.org 원본 보기 ↗</a>';
    }
    if (a.article_url) {
      actions += '<a class="btn btn-outline" href="' + esc(a.article_url) + '" target="_blank" rel="noopener">학회지 논문 페이지 ↗</a>';
    }
    actions += '<button type="button" class="btn btn-outline" data-copy-article-link="' + esc(a.id || "") + '">' + SHARE_ICON + ' 이 논문 링크 복사</button>';

    var audioHtml = "";
    if (hasAudio) {
      var n = audio.narration;
      var d = audio.dialogue;
      var nMeta = '보이스 <b>' + esc(voiceLabel(n.voice)) + '</b> · 길이 <b>' + esc(fmtDuration(n.duration_sec)) + '</b> · ' +
        Math.round((n.bytes || 0) / 1024) + ' KB · 원문 낭독이 아닌 AI 해설 대본';
      var dMeta = '진행자 <b>' + esc(voiceLabel(d.voices && d.voices["진행자"])) + '</b> · 전문가 <b>' + esc(voiceLabel(d.voices && d.voices["전문가"])) +
        '</b> · 발화 <b>' + esc(d.turn_count) + '개</b> · 길이 <b>' + esc(fmtDuration(d.duration_sec)) + '</b>';

      audioHtml =
        '<section class="audio-section" aria-label="오디오 해설">' +
          playerHtml("narration", {
            file: n.file,
            durationSec: n.duration_sec,
            podcastTitle: "",
            voiceLine: "보이스 " + voiceLabel(n.voice),
            metaLine: nMeta,
            scriptHtml: paragraphs(scripts.narration)
          }) +
          playerHtml("dialogue", {
            file: d.file,
            durationSec: d.duration_sec,
            podcastTitle: scripts.podcast_title || "",
            voiceLine: "진행자 " + voiceLabel(d.voices && d.voices["진행자"]) + " · 전문가 " + voiceLabel(d.voices && d.voices["전문가"]),
            metaLine: dMeta,
            scriptHtml: dialogueTurnsHtml(scripts.dialogue)
          }) +
        '</section>';
    } else {
      audioHtml =
        '<section class="audio-section" aria-label="오디오 해설">' +
          '<div class="audio-empty"><strong>텍스트 전산화 시범 논문입니다.</strong> 복원 원문·현대어 번역·핵심 요약은 연결되어 있으나, ' +
          '1인 해설 나레이션과 2인 라디오 대담 음성은 아직 생성되지 않았습니다.</div>' +
        '</section>';
    }

    var tabDefs = [
      { id: "original", label: "복원 원문" },
      { id: "translation", label: "현대어 번역" },
      { id: "summary", label: "핵심 요약" },
      { id: "review", label: "검수 메모", count: rc.length }
    ];

    var tablistHtml = tabDefs.map(function (t, i) {
      return '<button type="button" role="tab" class="tab-btn' + (i === 0 ? " active" : "") +
        '" id="tab-' + t.id + '" data-tab="' + t.id + '" aria-selected="' + (i === 0 ? "true" : "false") +
        '" aria-controls="tab-panel">' + t.label +
        (t.count != null ? ' <span class="count">' + t.count + "</span>" : "") + "</button>";
    }).join("");

    app.innerHTML =
      '<a class="back-link" href="#/home">← 현황·목록으로</a>' +
      '<header class="detail-head">' +
        '<p class="eyebrow">' + eyebrow + "</p>" +
        '<h1 class="detail-title">' + esc(a.title) + "</h1>" +
        (modernTitle ? '<p class="detail-modern-title">' + esc(modernTitle) + "</p>" : "") +
        (hanjaTitle ? '<p class="detail-hanja">' + esc(hanjaTitle) + "</p>" : "") +
        '<p class="detail-authors"><span class="by">지은이</span>' + esc(a.authors) + "</p>" +
        (citation ?
          '<div class="detail-cite" role="group" aria-label="NLM(Vancouver) 인용 문헌">' +
            '<div class="detail-cite-head">' +
              '<span class="detail-cite-label">NLM(Vancouver) 인용</span>' +
              '<button type="button" class="copy-btn detail-cite-copy" data-copy-citation aria-label="NLM 인용 문헌 복사" title="NLM 인용 문헌 복사">복사</button>' +
            "</div>" +
            '<p class="detail-cite-text" id="detail-cite-text">' + esc(citation) + "</p>" +
          "</div>" : "") +
        '<p class="ai-badge">원문 판독·번역·음성은 AI 초안으로 검수 전입니다</p>' +
        '<div class="detail-actions">' + actions + "</div>" +
      "</header>" +
      audioHtml +
      '<section class="tabs-card" aria-label="논문 본문">' +
        '<div class="tabbar">' +
          '<div class="tablist" role="tablist" aria-label="본문 보기 전환">' + tablistHtml + "</div>" +
          '<button type="button" class="compare-toggle" id="compare-toggle" aria-pressed="false" aria-controls="tab-panel">⇄ 나란히 대조</button>' +
        "</div>" +
        '<div class="tab-panel" id="tab-panel" role="tabpanel" aria-labelledby="tab-original" tabindex="0"></div>' +
      "</section>" +
      '<p class="detail-foot">AI 전산화 파이프라인: Upstage document-parse(enhanced 300dpi) → solar-pro4 → edge-tts · 생성 ' +
        esc(art.generated_at_kst || "") + " · 원본 PDF는 공개 저장소에 재배포하지 않으며 jkom.org 원본 링크만 제공합니다.</p>";

    state.activeTab = "original";
    state.compare = false;

    // tabs
    var tabs = Array.prototype.slice.call(app.querySelectorAll(".tab-btn"));
    tabs.forEach(function (btn) {
      btn.addEventListener("click", function () { selectTab(art, btn.getAttribute("data-tab")); });
      btn.addEventListener("keydown", function (ev) {
        if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") return;
        var i = tabs.indexOf(btn);
        var next = ev.key === "ArrowRight" ? (i + 1) % tabs.length : (i - 1 + tabs.length) % tabs.length;
        tabs[next].focus();
        selectTab(art, tabs[next].getAttribute("data-tab"));
      });
    });

    // 나란히 대조 토글
    var compareBtn = document.getElementById("compare-toggle");
    if (compareBtn) {
      compareBtn.addEventListener("click", function () {
        state.compare = !state.compare;
        compareBtn.setAttribute("aria-pressed", state.compare ? "true" : "false");
        renderPanel(art);
      });
    }

    // 논문 링크 복사
    Array.prototype.forEach.call(app.querySelectorAll("[data-copy-article-link]"), function (btn) {
      btn.addEventListener("click", function () {
        copyAndToast(articleShareUrl(btn.getAttribute("data-copy-article-link")), "논문 링크를 복사했습니다.");
      });
    });

    // NLM 인용 복사 — 버튼에 '복사됨 ✓' 를 1.8초 표시
    var citeBtn = app.querySelector("[data-copy-citation]");
    if (citeBtn && citation) {
      var citeReset = null;
      citeBtn.addEventListener("click", function () {
        copyText(citation).then(function () {
          citeBtn.textContent = "복사됨 ✓";
          citeBtn.classList.add("is-copied");
          if (citeReset) clearTimeout(citeReset);
          citeReset = setTimeout(function () {
            citeBtn.textContent = "복사";
            citeBtn.classList.remove("is-copied");
          }, 1800);
        }).catch(function () {
          toast("인용 문헌을 복사하지 못했습니다. 문장을 길게 눌러 직접 복사해 주세요.");
        });
      });
    }

    // script toggles
    Array.prototype.forEach.call(app.querySelectorAll(".script-toggle"), function (btn) {
      btn.addEventListener("click", function () {
        var key = btn.getAttribute("data-script");
        var panel = document.getElementById("script-" + key);
        var open = panel.hasAttribute("hidden");
        if (open) panel.removeAttribute("hidden");
        else panel.setAttribute("hidden", "");
        btn.setAttribute("aria-expanded", open ? "true" : "false");
        btn.textContent = open ? "대본 접기 ▴" : "대본 보기 ▾";
      });
    });

    if (hasAudio) setupAudioPlayers();

    selectTab(art, "original");
  }

  /* ------------------------------ audio players ------------------------------ */
  function setupAudioPlayers() {
    var kinds = ["narration", "dialogue"];
    kinds.forEach(function (kind) {
      var audio = document.getElementById("audio-" + kind);
      if (!audio) return;
      var card = audio.closest(".audio-card");
      var playBtn = card.querySelector("[data-player-play]");
      var seek = card.querySelector(".player-seek");
      var curEl = card.querySelector(".t-cur");
      var durEl = card.querySelector(".t-dur");
      var dragging = false;

      function paintSeek() {
        var dur = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : 0;
        var frac = dur ? Math.min(1, audio.currentTime / dur) : 0;
        seek.style.setProperty("--p", (frac * 100).toFixed(2) + "%");
        if (!dragging) seek.value = String(Math.round(frac * 1000));
        curEl.textContent = fmtClock(audio.currentTime);
      }

      audio.addEventListener("loadedmetadata", function () {
        if (isFinite(audio.duration) && audio.duration > 0) durEl.textContent = fmtClock(audio.duration);
        paintSeek();
      });
      audio.addEventListener("timeupdate", paintSeek);
      audio.addEventListener("play", function () {
        card.classList.add("is-playing");
        playBtn.setAttribute("aria-label", playBtn.getAttribute("aria-label").replace(/재생$/, "일시정지"));
        kinds.forEach(function (other) {
          if (other === kind) return;
          var oa = document.getElementById("audio-" + other);
          if (oa && !oa.paused) oa.pause();
        });
      });
      audio.addEventListener("pause", function () {
        card.classList.remove("is-playing");
        playBtn.setAttribute("aria-label", playBtn.getAttribute("aria-label").replace(/일시정지$/, "재생"));
      });
      audio.addEventListener("ended", function () {
        card.classList.remove("is-playing");
        playBtn.setAttribute("aria-label", playBtn.getAttribute("aria-label").replace(/일시정지$/, "재생"));
        seek.value = "0";
        seek.style.setProperty("--p", "0%");
        curEl.textContent = "0:00";
      });

      playBtn.addEventListener("click", function () {
        if (audio.paused) {
          var pr = audio.play();
          if (pr && pr.catch) pr.catch(function () { toast("재생을 시작할 수 없습니다."); });
        } else {
          audio.pause();
        }
      });

      seek.addEventListener("input", function () {
        dragging = true;
        var dur = isFinite(audio.duration) && audio.duration > 0 ? audio.duration : 0;
        var frac = Number(seek.value) / 1000;
        seek.style.setProperty("--p", (frac * 100).toFixed(2) + "%");
        if (dur) {
          audio.currentTime = frac * dur;
          curEl.textContent = fmtClock(audio.currentTime);
        }
      });
      seek.addEventListener("change", function () { dragging = false; });

      var speedBtns = card.querySelectorAll(".player-speed button");
      Array.prototype.forEach.call(speedBtns, function (b) {
        b.addEventListener("click", function () {
          var rate = Number(b.getAttribute("data-rate")) || 1;
          audio.playbackRate = rate;
          Array.prototype.forEach.call(speedBtns, function (x) { x.classList.toggle("is-active", x === b); });
        });
      });
    });
  }

  /* ------------------------------ tabs / panels ------------------------------ */
  function selectTab(art, name) {
    state.activeTab = name;
    if (state.compare) {
      state.compare = false;
      var cb = document.getElementById("compare-toggle");
      if (cb) cb.setAttribute("aria-pressed", "false");
    }
    Array.prototype.forEach.call(app.querySelectorAll(".tab-btn"), function (btn) {
      var active = btn.getAttribute("data-tab") === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    renderPanel(art);
  }

  function renderPanel(art) {
    var panel = document.getElementById("tab-panel");
    if (!panel) return;
    if (state.compare) {
      panel.setAttribute("aria-labelledby", "tab-original");
      panel.innerHTML = compareHtml(art);
    } else {
      panel.setAttribute("aria-labelledby", "tab-" + state.activeTab);
      panel.innerHTML = tabContent(art, state.activeTab);
    }
    bindPanelCopy(art, panel);
  }

  function copyPayload(art, key) {
    var texts = art.texts || {};
    var parts;
    if (key === "original") { parts = reflowParagraphs(texts.restored_original); return parts.join("\n\n"); }
    if (key === "translation") { parts = reflowParagraphs(texts.modern_translation); return parts.join("\n\n"); }
    if (key === "summary") { parts = reflowParagraphs(art.summary); return parts.join("\n\n"); }
    if (key === "compare") {
      var o = reflowParagraphs(texts.restored_original).join("\n\n");
      var t = reflowParagraphs(texts.modern_translation).join("\n\n");
      return "[OCR 복원 원문]\n" + o + "\n\n[현대어 번역]\n" + t;
    }
    return "";
  }

  function bindPanelCopy(art, panel) {
    var labels = { original: "복원 원문", translation: "현대어 번역", summary: "핵심 요약", compare: "대조 본문" };
    Array.prototype.forEach.call(panel.querySelectorAll(".copy-btn[data-copy]"), function (btn) {
      btn.addEventListener("click", function () {
        var key = btn.getAttribute("data-copy");
        copyAndToast(copyPayload(art, key), (labels[key] || "본문") + "을 복사했습니다.");
      });
    });
  }

  function copyBtnHtml(key) {
    return '<button type="button" class="copy-btn" data-copy="' + key + '">복사</button>';
  }

  function compareHtml(art) {
    var texts = art.texts || {};
    return '<p class="tab-caption" style="margin-bottom:14px">나란히 대조 보기 — 왼쪽은 AI가 옮긴 <strong>현대어 번역</strong>, 오른쪽은 OCR을 읽기순서대로 복원한 <strong>국한문 원문</strong>입니다. 두 쪽 모두 검수 전 초안입니다.</p>' +
      '<div class="compare-grid">' +
        '<div class="compare-col">' +
          '<div class="compare-head"><span class="compare-label">현대어 번역 · Modern Korean</span>' + copyBtnHtml("translation") + '</div>' +
          '<div class="text-body">' + paragraphs(texts.modern_translation) + '</div>' +
        '</div>' +
        '<div class="compare-col is-original">' +
          '<div class="compare-head"><span class="compare-label">OCR 복원 원문 · Original</span>' + copyBtnHtml("original") + '</div>' +
          '<div class="text-body is-hanja">' + paragraphs(texts.restored_original) + '</div>' +
        '</div>' +
      '</div>';
  }

  function reviewHtml(art) {
    var rc = art.review_candidates || [];
    var oc = art.ocr_corrections || [];
    var h = '<div class="caption-row"><p class="tab-caption">사람이 원본과 대조해 확인해야 할 항목입니다 — ' + rc.length +
      '건. AI 교정안은 추정을 포함하므로 발행본에 그대로 반영하지 않습니다.</p></div>';
    if (!rc.length) {
      h += '<p class="muted">등록된 검수 유의점이 없습니다.</p>';
    } else {
      h += '<ol class="review-list">' + rc.map(function (c) {
        return "<li>" +
          '<div class="review-head"><span class="pill pill-warn">' + esc(c.location || "위치 미상") + "</span>" +
          "<strong>" + esc(c.issue || "") + "</strong></div>" +
          (c.detail ? "<p>" + esc(c.detail) + "</p>" : "") + "</li>";
      }).join("") + "</ol>";
    }
    if (oc.length) {
      h += '<details class="corrections"><summary>AI OCR 교정 내역 ' + oc.length + "건 보기</summary>" +
        '<div class="table-wrap"><table class="corrections-table"><thead><tr><th>OCR 판독</th><th>교정안</th><th>근거</th></tr></thead><tbody>' +
        oc.map(function (c) {
          return '<tr><td class="ocr">' + esc(c.ocr) + '</td><td class="fixed">' + esc(c.corrected) +
            "</td><td>" + esc(c.reason) + "</td></tr>";
        }).join("") + "</tbody></table></div></details>";
    }
    return h;
  }

  function tabContent(art, name) {
    var texts = art.texts || {};
    if (name === "translation") {
      return '<div class="caption-row"><p class="tab-caption">현대어 번역 — 국한문 원문을 AI가 현대 한국어로 옮긴 초안입니다. 검수 전입니다.</p>' +
          copyBtnHtml("translation") + "</div>" +
        '<div class="text-body">' + paragraphs(texts.modern_translation) + "</div>";
    }
    if (name === "summary") {
      return '<div class="caption-row"><p class="tab-caption">핵심 요약 — AI가 정리한 요약 초안입니다. 검수 전입니다.</p>' +
          copyBtnHtml("summary") + "</div>" +
        '<div class="text-body">' + paragraphs(art.summary) + "</div>";
    }
    if (name === "review") {
      return reviewHtml(art);
    }
    return '<div class="caption-row"><p class="tab-caption">복원 원문 — OCR 판독을 읽기순서대로 정리하고 AI가 교정한 국한문 초안입니다. 원문 이미지 대조 검수가 필요합니다.</p>' +
        copyBtnHtml("original") + "</div>" +
      '<div class="text-body is-hanja">' + paragraphs(texts.restored_original) + "</div>";
  }

  /* ------------------------------ init ------------------------------ */
  function init() {
    // 상단 링크 복사
    var share = document.getElementById("share-link");
    if (share) {
      share.addEventListener("click", function () {
        var url = state.articleId ? articleShareUrl(state.articleId) : pageBaseUrl();
        copyAndToast(url, "링크를 복사했습니다.");
      });
    }
    // 스크롤 버튼 위임
    document.addEventListener("click", function (ev) {
      var t = ev.target.closest ? ev.target.closest("[data-scroll-to]") : null;
      if (!t) return;
      if (route().name === "home") {
        var el = document.getElementById(t.getAttribute("data-scroll-to"));
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      } else {
        location.hash = "#/home";
        setTimeout(function () {
          var el2 = document.getElementById(t.getAttribute("data-scroll-to"));
          if (el2) el2.scrollIntoView({ behavior: "smooth", block: "start" });
        }, 300);
      }
    });
    // 브랜드/아카이브 링크: 홈에서 눌렀을 때 맨 위로
    Array.prototype.forEach.call(document.querySelectorAll('a[href="#/home"]'), function (a) {
      a.addEventListener("click", function (ev) {
        if (route().name === "home") {
          ev.preventDefault();
          window.scrollTo({ top: 0, behavior: "smooth" });
        }
      });
    });
    window.addEventListener("scroll", hideHeatTip, true);

    // "/" 키로 검색창에 바로 입력 (입력 중일 때는 무시)
    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "/" || ev.metaKey || ev.ctrlKey || ev.altKey) return;
      var t = ev.target;
      var tag = t && t.tagName ? t.tagName : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable)) return;
      var input = document.getElementById("filter-q");
      if (!input) return;
      ev.preventDefault();
      input.scrollIntoView({ block: "center" });
      input.focus();
      input.select();
    });

    loadIndex().then(function (idx) {
      state.index = idx;
      (idx.articles || []).forEach(buildSearchFields);
      readUrlState();
      render();
    }).catch(function (err) {
      app.innerHTML = '<div class="empty-state" style="margin-top:32px"><strong>데이터를 불러오지 못했습니다.</strong>' + esc(err.message) + "</div>";
    });
  }

  window.addEventListener("hashchange", function () {
    window.scrollTo(0, 0);
    render();
  });

  init();
})();
