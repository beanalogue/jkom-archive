/* 대한한의학회지 구논문 아카이브 — 정적 SPA (해시 라우팅, 프레임워크 없음) */
(function () {
  "use strict";

  var app = document.getElementById("app");
  var state = {
    index: null,
    filter: { year: "", issue: "", q: "" },
    articleId: null
  };
  var articleCache = {};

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

  function monthKo(monthStr, fallbackYear) {
    var str = String(monthStr || "");
    var m = str.match(/^([A-Za-z]{3})\s+(\d{4})$/);
    if (m && MONTHS[m[1]]) return m[2] + "년 " + MONTHS[m[1]] + "월";
    if (fallbackYear) return fallbackYear + "년";
    return str;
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
    if (!parts.length) return "<p class=\"muted\">내용이 비어 있습니다.</p>";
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
      renderHome();
    }
  }

  /* ------------------------------ home ------------------------------ */
  function renderHome() {
    var idx = state.index;
    var p = idx.progress;
    var issues = idx.issues || [];
    var first = issues[0];
    var last = issues[issues.length - 1];
    var pct = p.total_issues ? (p.issues_in_progress / p.total_issues * 100) : 0;
    var years = idx.years || [];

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

    // 권·호 탐색 칩 (연도별 그룹)
    var byYear = {};
    issues.forEach(function (i) { (byYear[i.year] = byYear[i.year] || []).push(i); });
    var chipsHtml = years.map(function (y) {
      var list = byYear[y] || [];
      return '<div class="year-group" data-year="' + y + '"><span class="year-label">' + y + '</span>' +
        list.map(function (i) {
          var tip = issueLabel(i) + " · " + statusKo(i.status) +
            (i.articles_total != null ? " · 전산화 " + i.articles_done + "/" + i.articles_total + "편" : "");
          return '<button type="button" class="chip ' + esc(i.status) + '" data-issue="' + esc(i.id) +
            '" data-year="' + i.year + '" title="' + esc(tip) + '">' + i.volume + "권 " + i.issue + "호</button>";
        }).join("") + '</div>';
    }).join("");

    var yearOptions = '<option value="">전체 연도</option>' + years.map(function (y) {
      return '<option value="' + y + '">' + y + "년</option>";
    }).join("");

    app.innerHTML =
      '<section class="hero">' +
        '<h1>대한한의학회지 구논문 아카이브</h1>' +
        '<p class="lede">대한한의학회지(JKOM) 제1권 1호부터 1960년대 구논문을 순차 전산화합니다. ' +
          '원문 복원, 현대어 번역, 핵심 요약, 1인 설명 나레이션과 2인 라디오 대담 팟캐스트를 ' +
          '한 논문씩 엮어 가는 공개 아카이브 초안입니다.</p>' +
        '<p class="ai-badge">원문 판독·번역·음성은 AI 초안으로 검수 전입니다</p>' +
      '</section>' +

      '<section class="dashboard" aria-label="전체 호 전산화 현황">' + dashHtml + '</section>' +

      '<section class="section" id="issues">' +
        '<div class="section-head"><h2>권·호 탐색</h2>' +
          '<div class="section-desc">' + p.total_issues + '개 호의 상태 — 호를 누르면 아래 논문 목록이 걸러집니다.</div></div>' +
        '<div class="issue-browser">' +
          '<div class="issue-browser-top"><span>1963년 1권 1호부터 연도·권·호 순</span><span>색: 진행(연한 청록) · 완료(진한 청록) · 대기(회색)</span></div>' +
          '<div class="issue-chips" id="issue-chips">' + chipsHtml + '</div>' +
        '</div>' +
      '</section>' +

      '<section class="section" id="articles">' +
        '<div class="section-head"><h2>논문 목록</h2>' +
          '<div class="section-desc">아카이브에 연결된 전산화 논문 — 순차 처리되면 이 목록에 추가됩니다.</div></div>' +
        '<div class="filters">' +
          '<label class="field">연도 <select id="filter-year" aria-label="연도 필터">' + yearOptions + '</select></label>' +
          '<label class="field">권·호 <select id="filter-issue" aria-label="권호 필터" disabled><option value="">연도 선택 후</option></select></label>' +
          '<label class="field search"><input id="filter-q" type="search" placeholder="제목·저자·게재번호 검색" aria-label="제목·저자·게재번호 검색" autocomplete="off"></label>' +
          '<span class="result-count" id="result-count"></span>' +
        '</div>' +
        '<div class="paper-list" id="paper-list"></div>' +
      '</section>';

    bindHomeEvents();
    syncFilterControls();
    applyFilters();
  }

  function bindHomeEvents() {
    var yearSel = document.getElementById("filter-year");
    var issueSel = document.getElementById("filter-issue");
    var qInput = document.getElementById("filter-q");
    var chips = document.getElementById("issue-chips");

    yearSel.addEventListener("change", function () {
      state.filter.year = yearSel.value;
      state.filter.issue = "";
      populateIssueSelect();
      applyFilters();
    });
    issueSel.addEventListener("change", function () {
      state.filter.issue = issueSel.value;
      applyFilters();
    });
    qInput.addEventListener("input", function () {
      state.filter.q = qInput.value.trim();
      applyFilters();
    });
    chips.addEventListener("click", function (ev) {
      var chip = ev.target.closest(".chip");
      if (!chip) return;
      var issueId = chip.getAttribute("data-issue");
      var issue = (state.index.issues || []).filter(function (i) { return i.id === issueId; })[0];
      if (!issue) return;
      state.filter.year = String(issue.year);
      state.filter.issue = issueId;
      syncFilterControls();
      applyFilters();
      var articlesEl = document.getElementById("articles");
      if (articlesEl) articlesEl.scrollIntoView({ behavior: "smooth", block: "start" });
    });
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
  }

  function paperCardHtml(a) {
    var badges = [];
    if (a.has_audio) {
      badges.push('<span class="pill pill-audio">1인 설명 ' + esc(fmtDuration(a.audio.narration_sec)) + "</span>");
      badges.push('<span class="pill pill-audio">2인 대담 ' + esc(fmtDuration(a.audio.dialogue_sec)) + "</span>");
    } else {
      badges.push('<span class="pill pill-muted">텍스트 전산화 시범 · 음성 미생성</span>');
    }
    if (a.pages) badges.push('<span class="pill">' + esc(a.pages) + "쪽</span>");
    if (a.review_candidates_count) badges.push('<span class="pill pill-warn">검수 유의점 ' + esc(a.review_candidates_count) + "</span>");

    var meta = "대한한의학회지 " + a.volume + "권 " + a.issue + "호 · " + esc(monthKo(a.issue_month, a.year)) +
      " · 게재번호 " + esc(a.number);
    return '<a class="paper-card" href="#/article/' + encodeURIComponent(a.id) + '" data-id="' + esc(a.id) + '">' +
      '<div class="paper-meta">' + meta + "</div>" +
      '<h3 class="paper-title">' + esc(a.title) + "</h3>" +
      '<div class="paper-authors">' + esc(a.authors) + "</div>" +
      (a.summary ? '<p class="paper-summary">' + esc(a.summary.replace(/\s+/g, " ")) + "</p>" : "") +
      '<div class="paper-badges">' + badges.join("") + "</div>" +
      "</a>";
  }

  function applyFilters() {
    var idx = state.index;
    var f = state.filter;
    var q = f.q.toLowerCase();
    var list = (idx.articles || []).filter(function (a) {
      if (f.year && String(a.year) !== f.year) return false;
      if (f.issue && issueIdOf(a) !== f.issue) return false;
      if (q) {
        var hay = [a.title, a.authors, a.number, a.podcast_title, a.issue_month].join(" ").toLowerCase();
        if (hay.indexOf(q) === -1) return false;
      }
      return true;
    });

    var countEl = document.getElementById("result-count");
    var listEl = document.getElementById("paper-list");
    if (countEl) countEl.textContent = list.length + "편 표시 / 전체 " + (idx.articles || []).length + "편";

    if (!list.length) {
      var msg;
      if (f.issue) {
        var iss = (idx.issues || []).filter(function (i) { return i.id === f.issue; })[0];
        if (iss) {
          var prog = iss.articles_total != null ? " · 전산화 " + iss.articles_done + "/" + iss.articles_total + "편" : "";
          msg = "<strong>" + esc(issueLabel(iss)) + "에는 아직 연결된 전산화 논문이 없습니다.</strong>" +
            "상태: " + esc(statusKo(iss.status)) + esc(prog) + ". 제1권 1호부터 순차적으로 전산화하고 있습니다.";
        } else {
          msg = "<strong>선택한 호에는 아직 전산화 논문이 없습니다.</strong>";
        }
      } else if (q) {
        msg = "<strong>검색 결과가 없습니다.</strong>다른 검색어나 필터를 시도해 보세요.";
      } else {
        msg = "<strong>조건에 맞는 전산화 논문이 없습니다.</strong>";
      }
      listEl.innerHTML = '<div class="empty-state">' + msg + "</div>";
    } else {
      listEl.innerHTML = list.map(paperCardHtml).join("");
    }

    // 활성 칩 표시
    var chips = document.querySelectorAll("#issue-chips .chip");
    Array.prototype.forEach.call(chips, function (c) {
      if (f.issue && c.getAttribute("data-issue") === f.issue) c.classList.add("active");
      else c.classList.remove("active");
    });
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

  function drawArticle(art) {
    var a = art.article || {};
    var texts = art.texts || {};
    var scripts = art.scripts || {};
    var audio = art.audio || {};
    var rc = art.review_candidates || [];
    var hasAudio = !!(audio.narration && audio.narration.file && audio.dialogue && audio.dialogue.file);

    var eyebrow = "대한한의학회지 " + a.volume + "권 " + a.issue + "호 · " + monthKo(a.issue_month, a.year) +
      " · 게재번호 " + esc(a.number) + (a.pages ? " · 원문 " + a.pages + "쪽" : "");

    var actions = "";
    if (a.pdf_url) {
      actions += '<a class="btn btn-primary" href="' + esc(a.pdf_url) + '" target="_blank" rel="noopener">jkom.org 원본 보기 ↗</a>';
    }
    if (a.article_url) {
      actions += '<a class="btn btn-outline" href="' + esc(a.article_url) + '" target="_blank" rel="noopener">학회지 논문 페이지 ↗</a>';
    }

    var audioHtml = "";
    if (hasAudio) {
      var n = audio.narration;
      var d = audio.dialogue;
      audioHtml =
        '<section class="audio-section" aria-label="오디오">' +
          '<div class="audio-card">' +
            '<div class="audio-head"><span class="audio-tag">1인 설명</span><h2>나레이션</h2></div>' +
            '<p class="audio-desc">한 명의 화자가 논문의 배경과 핵심 내용을 쉬운 현대어로 차분히 풀어 설명합니다.</p>' +
            '<p class="audio-meta">보이스 ' + esc(voiceLabel(n.voice)) + ' · ' + esc(fmtDuration(n.duration_sec)) +
              ' (' + esc(n.duration_sec) + '초) · ' + Math.round((n.bytes || 0) / 1024) + ' KB</p>' +
            '<audio id="audio-narration" controls preload="metadata" src="data/' + esc(n.file) + '"></audio>' +
            '<button type="button" class="script-toggle" data-script="narration" aria-expanded="false" aria-controls="script-narration">대본 보기 ▾</button>' +
            '<div class="script-panel" id="script-narration" hidden>' + paragraphs(scripts.narration) + '</div>' +
          '</div>' +
          '<div class="audio-card">' +
            '<div class="audio-head"><span class="audio-tag is-alt">2인 라디오 대담</span><h2>팟캐스트</h2></div>' +
            (scripts.podcast_title ? '<p class="podcast-title">“' + esc(scripts.podcast_title) + '”</p>' : "") +
            '<p class="audio-desc">진행자와 전문가가 청취자를 대신해 묻고 답하는 라디오 대담 형식입니다.</p>' +
            '<p class="audio-meta">진행자 ' + esc(voiceLabel(d.voices && d.voices["진행자"])) +
              ' · 전문가 ' + esc(voiceLabel(d.voices && d.voices["전문가"])) +
              ' · ' + esc(d.turn_count) + '개 발화 · ' + esc(fmtDuration(d.duration_sec)) + ' (' + esc(d.duration_sec) + '초)</p>' +
            '<audio id="audio-dialogue" controls preload="metadata" src="data/' + esc(d.file) + '"></audio>' +
            '<button type="button" class="script-toggle" data-script="dialogue" aria-expanded="false" aria-controls="script-dialogue">대본 보기 ▾</button>' +
            '<div class="script-panel" id="script-dialogue" hidden>' + dialogueTurnsHtml(scripts.dialogue) + '</div>' +
          '</div>' +
        '</section>';
    } else {
      audioHtml =
        '<section class="audio-section" aria-label="오디오">' +
          '<div class="audio-empty"><strong>텍스트 전산화 시범 논문입니다.</strong> 복원 원문·현대어 번역·핵심 요약은 연결되어 있으나, ' +
          '1인 설명 나레이션과 2인 라디오 대담 음성은 아직 생성되지 않았습니다.</div>' +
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
        '<p class="detail-authors">' + esc(a.authors) + "</p>" +
        '<p class="ai-badge">원문 판독·번역·음성은 AI 초안으로 검수 전입니다</p>' +
        (actions ? '<div class="detail-actions">' + actions + "</div>" : "") +
      "</header>" +
      audioHtml +
      '<section class="tabs-card" aria-label="논문 본문">' +
        '<div class="tablist" role="tablist" aria-label="본문 보기 전환">' + tablistHtml + "</div>" +
        '<div class="tab-panel" id="tab-panel" role="tabpanel" aria-labelledby="tab-original" tabindex="0"></div>' +
      "</section>" +
      '<p class="detail-foot">AI 전산화 파이프라인: Upstage document-parse(enhanced 300dpi) → solar-pro4 → edge-tts · 생성 ' +
        esc(art.generated_at_kst || "") + " · 원본 PDF는 공개 저장소에 재배포하지 않으며 jkom.org 원본 링크만 제공합니다.</p>";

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

    selectTab(art, "original");
  }

  function dialogueTurnsHtml(turns) {
    if (!turns || !turns.length) return '<p class="muted">대본이 비어 있습니다.</p>';
    return turns.map(function (t) {
      var isA = t.speaker === "진행자";
      return '<div class="turn"><span class="speaker ' + (isA ? "speaker-a" : "speaker-b") + '">' +
        esc(t.speaker) + "</span><p>" + esc(t.text) + "</p></div>";
    }).join("");
  }

  function selectTab(art, name) {
    Array.prototype.forEach.call(app.querySelectorAll(".tab-btn"), function (btn) {
      var active = btn.getAttribute("data-tab") === name;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    var panel = document.getElementById("tab-panel");
    if (!panel) return;
    panel.setAttribute("aria-labelledby", "tab-" + name);
    panel.innerHTML = tabContent(art, name);
  }

  function reviewHtml(art) {
    var rc = art.review_candidates || [];
    var oc = art.ocr_corrections || [];
    var h = '<p class="tab-caption">사람이 원본과 대조해 확인해야 할 항목입니다 — ' + rc.length + "건. AI 교정안은 추정을 포함하므로 발행본에 그대로 반영하지 않습니다.</p>";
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
      return '<p class="tab-caption">현대어 번역 — 국한문 원문을 AI가 현대 한국어로 옮긴 초안입니다. 검수 전입니다.</p>' +
        '<div class="text-body">' + paragraphs(texts.modern_translation) + "</div>";
    }
    if (name === "summary") {
      return '<p class="tab-caption">핵심 요약 — AI가 정리한 요약 초안입니다. 검수 전입니다.</p>' +
        '<div class="text-body">' + paragraphs(art.summary) + "</div>";
    }
    if (name === "review") {
      return reviewHtml(art);
    }
    return '<p class="tab-caption">복원 원문 — OCR 판독을 읽기순서대로 정리하고 AI가 교정한 국한문 초안입니다. 원문 이미지 대조 검수가 필요합니다.</p>' +
      '<div class="text-body is-hanja">' + paragraphs(texts.restored_original) + "</div>";
  }

  /* ------------------------------ init ------------------------------ */
  function init() {
    loadIndex().then(function (idx) {
      state.index = idx;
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
