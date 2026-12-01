(function () {
  "use strict";

  const KEYS = ["A", "B", "C", "D", "E", "F"];
  const body = document.body;
  const adminPath = body.dataset.adminPath;
  let isAuth = body.dataset.authenticated === "true";
  let ws = null;
  let timerTick = null;

  const els = {
    loginCard: document.getElementById("admin-login-card"),
    loginForm: document.getElementById("admin-login-form"),
    passwordInput: document.getElementById("admin-password"),
    loginError: document.getElementById("admin-login-error"),
    dashboard: document.getElementById("admin-dashboard"),
    logoutBtn: document.getElementById("admin-logout-btn"),
    toast: document.getElementById("admin-toast"),

    statMode: document.getElementById("stat-mode"),
    statStatus: document.getElementById("stat-status"),
    statPlayers: document.getElementById("stat-players"),
    statOnline: document.getElementById("stat-online"),
    statProgress: document.getElementById("stat-progress"),
    timerPill: document.getElementById("admin-timer-pill"),

    btnNext: document.getElementById("btn-next"),
    btnPause: document.getElementById("btn-pause"),
    btnReveal: document.getElementById("btn-reveal"),
    btnEnd: document.getElementById("btn-end"),
    btnReload: document.getElementById("btn-reload"),
    btnResetKeep: document.getElementById("btn-reset-keep"),
    btnResetAll: document.getElementById("btn-reset-all"),

    answeredPill: document.getElementById("admin-answered-pill"),
    qText: document.getElementById("admin-q-text"),
    qMedia: document.getElementById("admin-q-media"),
    qImg: document.getElementById("admin-q-img"),
    distList: document.getElementById("admin-dist"),
    leaderboard: document.getElementById("admin-leaderboard"),
    participantsBody: document.getElementById("admin-participants-body"),
  };

  function showToast(msg, kind = "info") {
    els.toast.className = `alert ${kind}`;
    els.toast.textContent = msg;
    els.toast.classList.remove("hidden");
    setTimeout(() => els.toast.classList.add("hidden"), 4000);
  }

  async function postAction(endpoint, confirmMsg) {
    if (confirmMsg && !window.confirm(confirmMsg)) return;
    try {
      const res = await fetch(`${adminPath}${endpoint}`, { method: "POST" });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Action failed.", "error");
        return;
      }
      renderState(data);
      if (endpoint === "/reload") {
        showToast(`Reloaded ${data.reloaded_count} questions cleanly!`, "success");
      }
    } catch (_) {
      showToast("Network error while contacting server.", "error");
    }
  }

  function renderState(s) {
    if (!s) return;
    els.statMode.textContent = s.mode;
    els.statStatus.textContent = s.status;
    els.statPlayers.textContent = String(s.participant_count);
    els.statOnline.textContent = String(s.online_count);
    const cur = s.current_q_index >= 0 ? s.current_q_index + 1 : 0;
    els.statProgress.textContent = `${cur} / ${s.total_questions}`;

    els.btnNext.textContent =
      s.status === "waiting"
        ? "Start Quiz"
        : s.mode === "live" && cur >= s.total_questions
        ? "Finish Quiz"
        : "Next Question";
    els.btnPause.textContent = s.status === "paused" ? "Resume" : "Pause";
    els.btnReveal.disabled = s.mode !== "live" || !s.question || !s.reveal_enabled;

    clearInterval(timerTick);
    if (s.question && s.mode === "live") {
      let rem = s.question.remaining_ms || 0;
      const updateTimer = () => {
        const secs = Math.max(0, Math.ceil(rem / 1000));
        els.timerPill.textContent =
          s.status === "question" ? `${secs}s left` : s.status.toUpperCase();
      };
      updateTimer();
      if (s.status === "question" && rem > 0) {
        const deadline = Date.now() + rem;
        timerTick = setInterval(() => {
          rem = deadline - Date.now();
          updateTimer();
          if (rem <= 0) clearInterval(timerTick);
        }, 300);
      }
    } else {
      els.timerPill.textContent = s.status.toUpperCase();
    }

    // Current question & distribution
    if (s.question) {
      const q = s.question;
      els.answeredPill.textContent = `${q.answered_count} / ${s.participant_count} answered`;
      els.qText.textContent = `Q${q.index} (${q.animation}): ${q.question}`;

      if (q.image_url) {
        els.qMedia.classList.remove("hidden");
        els.qImg.src = q.image_url;
      } else {
        els.qMedia.classList.add("hidden");
        els.qImg.removeAttribute("src");
      }

      const totalVotes = Math.max(
        1,
        (q.distribution || []).reduce((a, b) => a + b, 0)
      );
      els.distList.innerHTML = "";
      q.options.forEach((opt, idx) => {
        const count = (q.distribution && q.distribution[idx]) || 0;
        const pct = Math.round((count / totalVotes) * 100);
        const item = document.createElement("div");
        item.className = "dist-item";

        const head = document.createElement("div");
        head.className = "dist-head";

        const label = document.createElement("span");
        label.textContent = `${KEYS[idx] || idx + 1}. ${opt}${idx === q.answer ? " ✓" : ""}`;

        const counts = document.createElement("span");
        counts.textContent = `${count} (${pct}%)`;

        head.appendChild(label);
        head.appendChild(counts);

        const track = document.createElement("div");
        track.className = "dist-track";

        const bar = document.createElement("div");
        bar.className = "dist-bar" + (idx === q.answer ? " is-correct" : "");
        bar.style.transform = `scaleX(${(count / totalVotes).toFixed(4)})`;

        track.appendChild(bar);
        item.appendChild(head);
        item.appendChild(track);
        els.distList.appendChild(item);
      });
    } else {
      els.answeredPill.textContent = "0 answered";
      els.qText.textContent =
        s.status === "ended" ? "Quiz finished!" : "In lobby — click Start Quiz when ready.";
      els.qMedia.classList.add("hidden");
      els.distList.innerHTML = "";
    }

    // Leaderboard
    els.leaderboard.innerHTML = "";
    (s.leaderboard || []).forEach((row) => {
      const li = document.createElement("li");
      li.className = "lb-row";

      const left = document.createElement("div");
      left.className = "lb-left";

      const rank = document.createElement("span");
      rank.className = "lb-rank";
      rank.textContent = String(row.rank);

      const name = document.createElement("span");
      name.className = "lb-name";
      name.textContent = row.name;

      left.appendChild(rank);
      left.appendChild(name);

      const score = document.createElement("span");
      score.className = "lb-score";
      score.textContent = `${row.score} pts`;

      li.appendChild(left);
      li.appendChild(score);
      els.leaderboard.appendChild(li);
    });

    // Participants table
    els.participantsBody.innerHTML = "";
    (s.participants || []).forEach((p) => {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      tdName.textContent = p.name;

      const tdStatus = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = `pill ${p.online ? "success" : ""}`;
      badge.textContent = p.online ? "Online" : "Offline";
      tdStatus.appendChild(badge);

      const tdScore = document.createElement("td");
      tdScore.textContent = String(p.score);

      const tdStreak = document.createElement("td");
      tdStreak.textContent = String(p.streak);

      const tdBlur = document.createElement("td");
      tdBlur.textContent = String(p.tab_blurs);
      if (p.tab_blurs >= 3) {
        tdBlur.style.color = "var(--secondary)";
        tdBlur.style.fontWeight = "700";
      }

      const tdAct = document.createElement("td");
      const kickBtn = document.createElement("button");
      kickBtn.type = "button";
      kickBtn.className = "btn btn-danger btn-sm";
      kickBtn.textContent = "Kick";
      kickBtn.addEventListener("click", async () => {
        if (!window.confirm(`Kick ${p.name}?`)) return;
        const res = await fetch(`${adminPath}/kick`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ participant_id: p.id }),
        });
        if (res.ok) {
          renderState(await res.json());
        }
      });
      tdAct.appendChild(kickBtn);

      tr.appendChild(tdName);
      tr.appendChild(tdStatus);
      tr.appendChild(tdScore);
      tr.appendChild(tdStreak);
      tr.appendChild(tdBlur);
      tr.appendChild(tdAct);
      els.participantsBody.appendChild(tr);
    });
  }

  function connectAdminWS() {
    if (ws && ws.readyState === WebSocket.OPEN) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}${adminPath}/ws`);
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") renderState(msg.data);
      } catch (_) {}
    };
    ws.onclose = (ev) => {
      if (ev.code !== 4001 && isAuth) {
        setTimeout(connectAdminWS, 2000);
      }
    };
  }

  async function enterDashboard() {
    isAuth = true;
    els.loginCard.classList.add("hidden");
    els.dashboard.classList.remove("hidden");
    els.logoutBtn.classList.remove("hidden");
    const res = await fetch(`${adminPath}/state`);
    if (res.ok) {
      renderState(await res.json());
      connectAdminWS();
    }
  }

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    els.loginError.classList.add("hidden");
    const res = await fetch(`${adminPath}/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: els.passwordInput.value }),
    });
    const data = await res.json();
    if (!res.ok) {
      els.loginError.textContent = data.detail || "Sign-in failed.";
      els.loginError.classList.remove("hidden");
      return;
    }
    els.passwordInput.value = "";
    await enterDashboard();
    renderState(data);
  });

  els.logoutBtn.addEventListener("click", async () => {
    await fetch(`${adminPath}/logout`, { method: "POST" });
    isAuth = false;
    if (ws) ws.close();
    els.dashboard.classList.add("hidden");
    els.logoutBtn.classList.add("hidden");
    els.loginCard.classList.remove("hidden");
  });

  els.btnNext.addEventListener("click", () => postAction("/next"));
  els.btnPause.addEventListener("click", () => postAction("/pause"));
  els.btnReveal.addEventListener("click", () => postAction("/reveal"));
  els.btnEnd.addEventListener("click", () => postAction("/end", "End the quiz now?"));
  els.btnReload.addEventListener("click", () => postAction("/reload"));
  els.btnResetKeep.addEventListener("click", () =>
    postAction("/reset?keep_participants=true", "Reset all scores and return to lobby (keep participants)?")
  );
  els.btnResetAll.addEventListener("click", () =>
    postAction("/reset?keep_participants=false", "Full reset: remove all participants and scores?")
  );

  if (isAuth) {
    enterDashboard();
  }
})();
