(function () {
  "use strict";

  const KEYS = ["A", "B", "C", "D", "E", "F"];
  const els = {
    playersPill: document.getElementById("screen-players-pill"),
    statusPill: document.getElementById("screen-status-pill"),
    lobby: document.getElementById("screen-lobby"),
    joinUrl: document.getElementById("screen-join-url"),
    active: document.getElementById("screen-active"),
    qCard: document.getElementById("screen-question-card"),
    timerFill: document.getElementById("screen-timer-fill"),
    qProgress: document.getElementById("screen-q-progress"),
    qAnswered: document.getElementById("screen-q-answered"),
    qTimer: document.getElementById("screen-q-timer"),
    qText: document.getElementById("screen-q-text"),
    qMedia: document.getElementById("screen-q-media"),
    qImg: document.getElementById("screen-q-img"),
    qOptions: document.getElementById("screen-q-options"),
    dist: document.getElementById("screen-dist"),
    leaderboard: document.getElementById("screen-leaderboard"),
    ended: document.getElementById("screen-ended"),
    podium: document.getElementById("screen-podium"),
    endedLeaderboard: document.getElementById("screen-ended-leaderboard"),
  };

  let currentQId = null;
  let timerInterval = null;
  let ws = null;

  els.joinUrl.textContent = location.origin;

  const prefersReducedMotion = () =>
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function renderLeaderboard(listEl, rows) {
    const oldTop = new Map();
    if (!prefersReducedMotion()) {
      Array.from(listEl.children).forEach((li) => {
        if (li.dataset.pid) oldTop.set(li.dataset.pid, li.getBoundingClientRect().top);
      });
    }

    listEl.innerHTML = "";
    (rows || []).forEach((row) => {
      const li = document.createElement("li");
      li.className = "lb-row";
      li.dataset.pid = row.id;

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
      listEl.appendChild(li);
    });

    if (!prefersReducedMotion() && oldTop.size > 0) {
      Array.from(listEl.children).forEach((li) => {
        const prev = oldTop.get(li.dataset.pid);
        if (prev !== undefined) {
          const dy = prev - li.getBoundingClientRect().top;
          if (Math.abs(dy) > 1) {
            li.style.transition = "none";
            li.style.transform = `translate3d(0, ${dy}px, 0)`;
            requestAnimationFrame(() => {
              li.style.transition = "transform 340ms cubic-bezier(0.22, 1, 0.36, 1)";
              li.style.transform = "translate3d(0, 0, 0)";
            });
          }
        }
      });
    }
  }

  function renderPodium(container, podiumRows) {
    container.innerHTML = "";
    const slots = [
      { idx: 1, cls: "second", medal: "2nd" },
      { idx: 0, cls: "first", medal: "1st" },
      { idx: 2, cls: "third", medal: "3rd" },
    ];
    slots.forEach(({ idx, cls, medal }) => {
      const row = podiumRows[idx];
      const div = document.createElement("div");
      div.className = `podium-slot ${cls}`;
      const nameEl = document.createElement("div");
      nameEl.className = "podium-name";
      nameEl.textContent = row ? row.name : "—";
      const ptsEl = document.createElement("div");
      ptsEl.className = "podium-pts";
      ptsEl.textContent = row ? `${row.score} pts` : "";
      const block = document.createElement("div");
      block.className = "podium-block";
      block.textContent = medal;
      div.appendChild(nameEl);
      div.appendChild(ptsEl);
      div.appendChild(block);
      container.appendChild(div);
    });
  }

  function startTimer(totalSec, remMs, running) {
    clearInterval(timerInterval);
    const totalMs = Math.max(1000, totalSec * 1000);
    const rem = Math.max(0, Math.min(totalMs, remMs));
    els.timerFill.style.transition = "none";
    els.timerFill.style.transform = `scaleX(${(rem / totalMs).toFixed(4)})`;
    els.timerFill.classList.toggle("low", rem <= 5000);

    const updateText = (ms) => {
      els.qTimer.textContent = `${Math.max(0, Math.ceil(ms / 1000))}s`;
      els.timerFill.classList.toggle("low", ms <= 5000);
    };
    updateText(rem);
    if (!running || rem <= 0) return;

    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        els.timerFill.style.transition = `transform ${rem}ms linear`;
        els.timerFill.style.transform = "scaleX(0)";
      });
    });

    const deadline = Date.now() + rem;
    timerInterval = setInterval(() => {
      const left = deadline - Date.now();
      updateText(left);
      if (left <= 0) clearInterval(timerInterval);
    }, 250);
  }

  function renderState(s) {
    if (!s) return;
    els.playersPill.textContent = `${s.participant_count} joined`;
    els.statusPill.textContent = s.status.toUpperCase();

    if (s.status === "waiting") {
      clearInterval(timerInterval);
      currentQId = null;
      els.lobby.classList.remove("hidden");
      els.active.classList.add("hidden");
      els.ended.classList.add("hidden");
      return;
    }

    if (s.status === "ended") {
      clearInterval(timerInterval);
      currentQId = null;
      els.lobby.classList.add("hidden");
      els.active.classList.add("hidden");
      els.ended.classList.remove("hidden");
      renderPodium(els.podium, s.podium || []);
      renderLeaderboard(els.endedLeaderboard, s.leaderboard || []);
      return;
    }

    els.lobby.classList.add("hidden");
    els.ended.classList.add("hidden");
    els.active.classList.remove("hidden");

    renderLeaderboard(els.leaderboard, s.leaderboard || []);

    if (s.question) {
      const q = s.question;
      const isNew = q.id !== currentQId;
      els.qProgress.textContent = `Question ${q.index} of ${q.total}`;
      els.qAnswered.textContent = `${q.answered_count} answered`;

      if (isNew) {
        currentQId = q.id;
        els.qCard.classList.remove("anim-fade-in", "anim-rise-in");
        void els.qCard.offsetWidth;
        els.qCard.classList.add("anim-rise-in");

        els.qText.textContent = q.question;
        if (q.image_url) {
          els.qMedia.classList.remove("hidden");
          els.qImg.src = q.image_url;
        } else {
          els.qMedia.classList.add("hidden");
          els.qImg.removeAttribute("src");
        }
      }

      els.qOptions.innerHTML = "";
      const correctIdx = s.reveal ? s.reveal.correct_option : null;
      q.options.forEach((opt, idx) => {
        const div = document.createElement("div");
        div.className = "screen-option";
        if (correctIdx !== null) {
          div.classList.add(idx === correctIdx ? "is-correct" : "is-dimmed");
        }
        const k = document.createElement("span");
        k.className = "option-key";
        k.textContent = KEYS[idx] || String(idx + 1);
        const lbl = document.createElement("span");
        lbl.textContent = opt;
        div.appendChild(k);
        div.appendChild(lbl);
        els.qOptions.appendChild(div);
      });

      if (s.reveal && Array.isArray(s.reveal.distribution)) {
        els.dist.classList.remove("hidden");
        const total = Math.max(1, s.reveal.distribution.reduce((a, b) => a + b, 0));
        els.dist.innerHTML = "";
        q.options.forEach((opt, idx) => {
          const cnt = s.reveal.distribution[idx] || 0;
          const item = document.createElement("div");
          item.className = "dist-item";
          const head = document.createElement("div");
          head.className = "dist-head";
          const l = document.createElement("span");
          l.textContent = `${KEYS[idx] || idx + 1}. ${opt}`;
          const r = document.createElement("span");
          r.textContent = `${cnt}`;
          head.appendChild(l);
          head.appendChild(r);
          const track = document.createElement("div");
          track.className = "dist-track";
          const bar = document.createElement("div");
          bar.className = "dist-bar" + (idx === correctIdx ? " is-correct" : "");
          bar.style.transform = `scaleX(${(cnt / total).toFixed(4)})`;
          track.appendChild(bar);
          item.appendChild(head);
          item.appendChild(track);
          els.dist.appendChild(item);
        });
      } else {
        els.dist.classList.add("hidden");
      }

      startTimer(q.time_limit, q.remaining_ms, s.status === "question");
    } else {
      els.qProgress.textContent = "Self-Paced Mode";
      els.qAnswered.textContent = `${s.participant_count} playing`;
      els.qTimer.textContent = "Live";
      els.qText.textContent = "Participants are playing at their own pace — watch the leaderboard!";
      els.qOptions.innerHTML = "";
      els.qMedia.classList.add("hidden");
      els.dist.classList.add("hidden");
    }
  }

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/screen`);
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") renderState(msg.data);
      } catch (_) {}
    };
    ws.onclose = () => setTimeout(connect, 2000);
  }

  fetch("/api/screen/state")
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (data) renderState(data);
      connect();
    })
    .catch(() => connect());
})();
