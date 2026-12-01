(function () {
  "use strict";

  const KEYS = ["A", "B", "C", "D", "E", "F"];
  const WAITING_LINES = [
    "Waiting for the host to start the quiz...",
    "Grab a cozy seat — starting soon!",
    "Shuffling the question cards...",
    "Warming up the scoreboard..."
  ];

  const els = {
    srStatus: document.getElementById("sr-status"),
    connPill: document.getElementById("conn-pill"),
    connText: document.getElementById("conn-text"),
    scorePill: document.getElementById("score-pill"),
    viewJoin: document.getElementById("view-join"),
    viewWaiting: document.getElementById("view-waiting"),
    viewPaused: document.getElementById("view-paused"),
    viewQuestion: document.getElementById("view-question"),
    viewLeaderboard: document.getElementById("view-leaderboard"),
    viewEnded: document.getElementById("view-ended"),
    viewError: document.getElementById("view-error"),

    joinForm: document.getElementById("join-form"),
    playerName: document.getElementById("player-name"),
    joinError: document.getElementById("join-error"),
    joinBtn: document.getElementById("join-btn"),

    waitingName: document.getElementById("waiting-name"),
    waitingCopy: document.getElementById("waiting-copy"),

    qBody: document.getElementById("q-body"),
    qTimerFill: document.getElementById("q-timer-fill"),
    qProgress: document.getElementById("q-progress"),
    qTimerText: document.getElementById("q-timer-text"),
    qText: document.getElementById("q-text"),
    qMediaWrap: document.getElementById("q-media-wrap"),
    qMediaImg: document.getElementById("q-media-img"),
    qOptions: document.getElementById("q-options"),
    qFeedback: document.getElementById("q-feedback"),

    myRankPill: document.getElementById("my-rank-pill"),
    playerLeaderboard: document.getElementById("player-leaderboard"),
    finalRankPill: document.getElementById("final-rank-pill"),
    finalSummary: document.getElementById("final-summary"),
    playerPodium: document.getElementById("player-podium"),
    endedLeaderboard: document.getElementById("ended-leaderboard"),

    errorTitle: document.getElementById("error-title"),
    errorMessage: document.getElementById("error-message"),
    retryBtn: document.getElementById("retry-btn"),
  };

  let state = null;
  let ws = null;
  let reconnectDelay = 1000;
  let reconnectTimer = null;
  let pingTimer = null;
  let countdownInterval = null;
  let currentQuestionId = null;
  let typewriterTimers = [];
  let lockedChoice = null;
  let selfPacedAdvanceTimer = null;
  let selfPacedTimeoutSent = false;
  let waitingLineIdx = 0;

  const prefersReducedMotion = () =>
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function announce(msg) {
    if (els.srStatus) els.srStatus.textContent = msg;
  }

  function setConnStatus(status, label) {
    els.connPill.classList.remove("hidden", "success", "warning", "secondary");
    if (status === "ok") {
      els.connPill.classList.add("success");
    } else if (status === "warn") {
      els.connPill.classList.add("warning");
    } else {
      els.connPill.classList.add("secondary");
    }
    els.connText.textContent = label;
  }

  function hideAllViews() {
    els.viewJoin.classList.add("hidden");
    els.viewWaiting.classList.add("hidden");
    els.viewPaused.classList.add("hidden");
    els.viewQuestion.classList.add("hidden");
    els.viewLeaderboard.classList.add("hidden");
    els.viewEnded.classList.add("hidden");
    els.viewError.classList.add("hidden");
  }

  function clearTypewriter() {
    typewriterTimers.forEach((t) => clearTimeout(t));
    typewriterTimers = [];
  }

  function clearCountdown() {
    if (countdownInterval) {
      clearInterval(countdownInterval);
      countdownInterval = null;
    }
  }

  function startTimerBar(totalSeconds, remainingMs, paused) {
    clearCountdown();
    const totalMs = Math.max(1000, totalSeconds * 1000);
    const rem = Math.max(0, Math.min(totalMs, remainingMs));
    const ratio = rem / totalMs;
    const fill = els.qTimerFill;

    fill.style.transition = "none";
    fill.style.transform = `scaleX(${ratio.toFixed(4)})`;
    fill.classList.toggle("low", rem <= 5000);

    const updateText = (msLeft) => {
      const secs = Math.max(0, Math.ceil(msLeft / 1000));
      els.qTimerText.textContent = paused ? `${secs}s (paused)` : `${secs}s`;
      fill.classList.toggle("low", msLeft <= 5000);
    };
    updateText(rem);

    if (paused || rem <= 0) {
      return;
    }

    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        fill.style.transition = `transform ${rem}ms linear`;
        fill.style.transform = "scaleX(0)";
      });
    });

    const deadline = Date.now() + rem;
    countdownInterval = setInterval(() => {
      const left = deadline - Date.now();
      updateText(left);
      if (left <= 0) {
        clearCountdown();
        if (
          state &&
          state.mode === "self_paced" &&
          state.status === "question" &&
          lockedChoice === null &&
          !selfPacedTimeoutSent
        ) {
          selfPacedTimeoutSent = true;
          advanceTimedOutSelfPaced();
        }
      }
    }, 250);
  }

  async function advanceTimedOutSelfPaced() {
    try {
      const res = await fetch("/api/advance", { method: "POST" });
      if (res.ok) {
        const nextState = await res.json();
        applyServerState(nextState);
      }
    } catch (_) {
      // WebSocket or retry will recover
    }
  }

  function renderQuestionContent(q, baseOptionDelayMs) {
    clearTypewriter();
    els.qProgress.textContent = `Question ${q.index} of ${q.total}`;

    // Question text (typewriter splits into opacity-animated word spans with zero layout reflow)
    els.qText.textContent = "";
    if (q.animation === "typewriter" && !prefersReducedMotion()) {
      const words = q.question.split(/(\s+)/);
      const stepMs = Math.min(45, Math.max(18, Math.floor(1100 / Math.max(1, words.length))));
      let delay = 40;
      const frag = document.createDocumentFragment();
      const wordSpans = [];
      words.forEach((part) => {
        if (/^\s+$/.test(part)) {
          frag.appendChild(document.createTextNode(part));
        } else {
          const span = document.createElement("span");
          span.className = "tw-word";
          span.textContent = part;
          frag.appendChild(span);
          wordSpans.push({ span, delay });
          delay += stepMs;
        }
      });
      els.qText.appendChild(frag);
      wordSpans.forEach(({ span, delay: d }) => {
        const tid = setTimeout(() => span.classList.add("is-shown"), d);
        typewriterTimers.push(tid);
      });
      baseOptionDelayMs = delay + 80;
    } else {
      els.qText.textContent = q.question;
    }

    // Optional image with decode preload
    if (q.image_url) {
      els.qMediaWrap.classList.remove("hidden");
      els.qMediaImg.style.opacity = "0";
      const loader = new Image();
      loader.onload = () => {
        const finish = () => {
          if (currentQuestionId === q.id) {
            els.qMediaImg.src = q.image_url;
            els.qMediaImg.style.transition = "opacity 220ms ease";
            els.qMediaImg.style.opacity = "1";
          }
        };
        if (typeof loader.decode === "function") {
          loader.decode().then(finish).catch(finish);
        } else {
          finish();
        }
      };
      loader.src = q.image_url;
    } else {
      els.qMediaWrap.classList.add("hidden");
      els.qMediaImg.removeAttribute("src");
    }

    // Options
    els.qOptions.innerHTML = "";
    const isClosed = state.status !== "question";
    const alreadyAnswered = q.already_answered || lockedChoice !== null;
    const chosen = q.chosen_option !== null && q.chosen_option !== undefined ? q.chosen_option : lockedChoice;

    q.options.forEach((optText, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "option-btn";
      if (q.animation !== "none") {
        btn.classList.add("option-stagger");
        btn.style.setProperty("--stagger-i", String(idx));
        btn.style.setProperty("--base-delay", `${baseOptionDelayMs}ms`);
      }
      btn.dataset.idx = String(idx);
      btn.setAttribute("aria-label", `Option ${KEYS[idx] || idx + 1}: ${optText}`);
      btn.disabled = alreadyAnswered || isClosed;

      const keySpan = document.createElement("span");
      keySpan.className = "option-key";
      keySpan.textContent = KEYS[idx] || String(idx + 1);

      const labelSpan = document.createElement("span");
      labelSpan.className = "option-label";
      labelSpan.textContent = optText;

      btn.appendChild(keySpan);
      btn.appendChild(labelSpan);

      if (chosen !== null && chosen !== undefined) {
        if (idx === chosen) {
          btn.classList.add("is-selected");
          btn.setAttribute("aria-pressed", "true");
        } else {
          btn.classList.add("is-dimmed");
        }
      }

      btn.addEventListener("click", () => handleSelectOption(idx));
      els.qOptions.appendChild(btn);
    });

    announce(`Question ${q.index} of ${q.total}. ${q.question}`);
  }

  function applyCardAnimation(q, wasQuestionVisible) {
    const card = els.viewQuestion;
    const animClasses = [
      "anim-fade-in",
      "anim-slide-out",
      "anim-slide-in",
      "anim-rise-in",
      "anim-flip-in",
      "anim-zoom-in",
    ];
    card.classList.remove(...animClasses);

    const anim = prefersReducedMotion() ? "fade" : (q.animation || "fade");

    if (anim === "morph" && wasQuestionVisible) {
      const firstRect = card.getBoundingClientRect();
      els.qBody.classList.add("is-fading");
      renderQuestionContent(q, 100);
      const lastRect = card.getBoundingClientRect();

      if (firstRect.width > 0 && firstRect.height > 0 && lastRect.width > 0 && lastRect.height > 0) {
        const dx = firstRect.left - lastRect.left;
        const dy = firstRect.top - lastRect.top;
        const sx = firstRect.width / lastRect.width;
        const sy = firstRect.height / lastRect.height;

        card.style.transition = "none";
        card.style.transformOrigin = "top left";
        card.style.transform = `translate3d(${dx}px, ${dy}px, 0) scale(${sx}, ${sy})`;
        card.getBoundingClientRect();

        requestAnimationFrame(() => {
          card.style.transition = "transform 360ms cubic-bezier(0.22, 1, 0.36, 1)";
          card.style.transform = "translate3d(0, 0, 0) scale(1, 1)";
          els.qBody.classList.remove("is-fading");
        });

        const cleanup = () => {
          card.style.transition = "";
          card.style.transform = "";
          card.style.transformOrigin = "";
          card.removeEventListener("transitionend", cleanup);
        };
        card.addEventListener("transitionend", cleanup);
      } else {
        els.qBody.classList.remove("is-fading");
      }
      return;
    }

    if (anim === "slide" && wasQuestionVisible) {
      card.classList.add("anim-slide-out");
      setTimeout(() => {
        card.classList.remove("anim-slide-out");
        renderQuestionContent(q, 90);
        void card.offsetWidth;
        card.classList.add("anim-slide-in");
      }, 190);
      return;
    }

    const baseDelay = anim === "none" ? 0 : 80;
    renderQuestionContent(q, baseDelay);
    void card.offsetWidth;

    if (anim === "fade" || anim === "morph" || anim === "typewriter") {
      card.classList.add("anim-fade-in");
    } else if (anim === "slide") {
      card.classList.add("anim-slide-in");
    } else if (anim === "rise") {
      card.classList.add("anim-rise-in");
    } else if (anim === "flip") {
      card.classList.add("anim-flip-in");
    } else if (anim === "zoom") {
      card.classList.add("anim-zoom-in");
    }
  }

  function updateRevealAndFeedback(nextState) {
    const q = nextState.question;
    if (!q) return;

    const buttons = Array.from(els.qOptions.querySelectorAll(".option-btn"));
    const chosen = q.chosen_option !== null && q.chosen_option !== undefined ? q.chosen_option : lockedChoice;

    if (nextState.status === "reveal" && nextState.reveal) {
      const correctIdx = nextState.reveal.correct_option;
      buttons.forEach((btn, idx) => {
        btn.disabled = true;
        btn.classList.remove("is-selected", "is-dimmed");
        if (idx === correctIdx) {
          btn.classList.add("is-correct");
        } else if (idx === chosen) {
          btn.classList.add("is-wrong");
        } else {
          btn.classList.add("is-dimmed");
        }
      });

      els.qFeedback.classList.remove("hidden", "info", "success", "error", "warning");
      if (nextState.reveal.is_correct) {
        els.qFeedback.classList.add("success");
        els.qFeedback.textContent = `Nice one! +${nextState.reveal.points_earned} pts`;
      } else if (chosen !== null && chosen !== undefined) {
        els.qFeedback.classList.add("error");
        els.qFeedback.textContent = "Not quite — ready for the next one!";
      } else {
        els.qFeedback.classList.add("warning");
        els.qFeedback.textContent = "Time's up on that one!";
      }
      announce(els.qFeedback.textContent);
      return;
    }

    if (nextState.status === "closed") {
      buttons.forEach((btn) => {
        btn.disabled = true;
      });
      els.qFeedback.classList.remove("hidden", "info", "success", "error", "warning");
      els.qFeedback.classList.add("info");
      els.qFeedback.textContent =
        chosen !== null && chosen !== undefined
          ? "Locked in! Waiting for host..."
          : "Time's up! Waiting for host...";
      return;
    }

    if (chosen !== null && chosen !== undefined) {
      buttons.forEach((btn, idx) => {
        btn.disabled = true;
        if (idx === chosen) {
          btn.classList.add("is-selected");
        } else {
          btn.classList.add("is-dimmed");
        }
      });
      els.qFeedback.classList.remove("hidden", "info", "success", "error", "warning");
      els.qFeedback.classList.add("info");
      els.qFeedback.textContent = "Locked in! Waiting for others...";
    } else {
      els.qFeedback.classList.add("hidden");
    }
  }

  function renderLeaderboardList(listEl, rows, myId) {
    const oldPositions = new Map();
    if (!prefersReducedMotion()) {
      Array.from(listEl.children).forEach((li) => {
        if (li.dataset.pid) {
          oldPositions.set(li.dataset.pid, li.getBoundingClientRect().top);
        }
      });
    }

    listEl.innerHTML = "";
    rows.forEach((row) => {
      const li = document.createElement("li");
      li.className = "lb-row";
      if (row.id === myId) li.classList.add("is-me");
      li.dataset.pid = row.id;

      const left = document.createElement("div");
      left.className = "lb-left";

      const rank = document.createElement("span");
      rank.className = "lb-rank";
      rank.textContent = String(row.rank);

      const name = document.createElement("span");
      name.className = "lb-name";
      name.textContent = row.name + (row.id === myId ? " (you)" : "");

      left.appendChild(rank);
      left.appendChild(name);

      const score = document.createElement("span");
      score.className = "lb-score";
      score.textContent = `${row.score} pts`;

      li.appendChild(left);
      li.appendChild(score);
      listEl.appendChild(li);
    });

    if (!prefersReducedMotion() && oldPositions.size > 0) {
      Array.from(listEl.children).forEach((li) => {
        const prevTop = oldPositions.get(li.dataset.pid);
        if (prevTop !== undefined) {
          const newTop = li.getBoundingClientRect().top;
          const dy = prevTop - newTop;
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

  async function handleSelectOption(idx) {
    if (!state || !state.question || state.status !== "question" || lockedChoice !== null) {
      return;
    }
    lockedChoice = idx;
    const buttons = Array.from(els.qOptions.querySelectorAll(".option-btn"));
    buttons.forEach((btn, bIdx) => {
      btn.disabled = true;
      if (bIdx === idx) {
        btn.classList.add("is-selected", "is-just-locked");
        btn.setAttribute("aria-pressed", "true");
      } else {
        btn.classList.add("is-dimmed");
      }
    });

    els.qFeedback.classList.remove("hidden", "error", "success", "warning");
    els.qFeedback.classList.add("info");
    els.qFeedback.textContent = "Locked in! Waiting for others...";
    announce("Answer locked in.");

    try {
      const res = await fetch("/api/answer", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question_id: state.question.id,
          option_index: idx,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        els.qFeedback.classList.remove("info");
        els.qFeedback.classList.add("warning");
        els.qFeedback.textContent = data.detail || "Could not submit answer.";
        return;
      }

      if (data.total_score !== undefined) {
        els.scorePill.textContent = `${data.total_score} pts`;
      }

      if (state.mode === "self_paced") {
        if (data.reveal) {
          const correctIdx = data.reveal.correct_option;
          buttons.forEach((btn, bIdx) => {
            btn.classList.remove("is-selected", "is-dimmed");
            if (bIdx === correctIdx) {
              btn.classList.add("is-correct");
            } else if (bIdx === idx) {
              btn.classList.add("is-wrong");
            } else {
              btn.classList.add("is-dimmed");
            }
          });
          els.qFeedback.classList.remove("info", "error", "success", "warning");
          if (data.reveal.is_correct) {
            els.qFeedback.classList.add("success");
            els.qFeedback.textContent = `Nice one! +${data.reveal.points_earned} pts`;
          } else {
            els.qFeedback.classList.add("error");
            els.qFeedback.textContent = "Not quite — moving onward!";
          }
        } else {
          els.qFeedback.textContent = "Locked in! Loading next question...";
        }

        clearTimeout(selfPacedAdvanceTimer);
        selfPacedAdvanceTimer = setTimeout(async () => {
          const nextRes = await fetch("/api/state");
          if (nextRes.ok) {
            const nextState = await nextRes.json();
            applyServerState(nextState);
          }
        }, data.reveal ? 1100 : 500);
      }
    } catch (_) {
      els.qFeedback.classList.remove("info");
      els.qFeedback.classList.add("warning");
      els.qFeedback.textContent = "Network hiccup while sending — reconnecting...";
    }
  }

  function applyServerState(nextState) {
    if (!nextState) return;
    if (nextState.kicked) {
      clearCountdown();
      hideAllViews();
      els.scorePill.classList.add("hidden");
      els.errorTitle.textContent = "You were removed from this session";
      els.errorMessage.textContent = "Ask the host if you think this was a mistake.";
      els.viewError.classList.remove("hidden");
      if (ws) ws.close();
      return;
    }

    const prevQuestionVisible = !els.viewQuestion.classList.contains("hidden");
    state = nextState;

    if (nextState.participant) {
      els.scorePill.classList.remove("hidden");
      els.scorePill.textContent = `${nextState.participant.score} pts`;
      els.waitingName.textContent = nextState.participant.name;
    }

    if (nextState.status === "waiting") {
      clearCountdown();
      currentQuestionId = null;
      lockedChoice = null;
      hideAllViews();
      els.viewWaiting.classList.remove("hidden");
      return;
    }

    if (nextState.status === "paused" && !nextState.question) {
      clearCountdown();
      hideAllViews();
      els.viewPaused.classList.remove("hidden");
      return;
    }

    if (nextState.status === "ended") {
      clearCountdown();
      currentQuestionId = null;
      lockedChoice = null;
      hideAllViews();
      els.viewEnded.classList.remove("hidden");
      if (nextState.participant) {
        els.finalRankPill.textContent = `Rank #${nextState.participant.rank} of ${nextState.participant.total_players}`;
        els.finalSummary.textContent = `${nextState.participant.name}, you finished with ${nextState.participant.score} points!`;
      }
      renderPodium(els.playerPodium, nextState.podium || []);
      renderLeaderboardList(
        els.endedLeaderboard,
        nextState.leaderboard || [],
        nextState.participant ? nextState.participant.id : ""
      );
      return;
    }

    if (nextState.question) {
      const q = nextState.question;
      const isNewQuestion = q.id !== currentQuestionId;
      hideAllViews();
      els.viewQuestion.classList.remove("hidden");

      if (isNewQuestion) {
        currentQuestionId = q.id;
        lockedChoice = q.chosen_option !== undefined ? q.chosen_option : null;
        selfPacedTimeoutSent = false;
        applyCardAnimation(q, prevQuestionVisible);
      }

      startTimerBar(q.time_limit, q.remaining_ms, nextState.status !== "question");
      updateRevealAndFeedback(nextState);

      if (
        (nextState.status === "closed" || nextState.status === "reveal") &&
        Array.isArray(nextState.leaderboard) &&
        nextState.leaderboard.length > 0
      ) {
        els.viewLeaderboard.classList.remove("hidden");
        if (nextState.participant) {
          els.myRankPill.textContent = `Your rank: #${nextState.participant.rank}`;
        }
        renderLeaderboardList(
          els.playerLeaderboard,
          nextState.leaderboard,
          nextState.participant ? nextState.participant.id : ""
        );
      }
    }
  }

  function connectWebSocket() {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    setConnStatus("warn", "Connecting...");

    ws.onopen = () => {
      reconnectDelay = 1000;
      setConnStatus("ok", "Live");
      clearInterval(pingTimer);
      pingTimer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 25000);
    };

    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "state") {
          applyServerState(msg.data);
        } else if (msg.type === "kicked") {
          applyServerState({ kicked: true });
        }
      } catch (_) {}
    };

    ws.onclose = (ev) => {
      clearInterval(pingTimer);
      if (ev.code === 4001 || ev.code === 4003) {
        return;
      }
      setConnStatus("warn", "Reconnecting...");
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(() => {
        reconnectDelay = Math.min(8000, reconnectDelay * 1.6);
        connectWebSocket();
      }, reconnectDelay);
    };
  }

  async function initSession() {
    try {
      const res = await fetch("/api/state");
      if (res.ok) {
        const data = await res.json();
        applyServerState(data);
        connectWebSocket();
        return;
      }
    } catch (_) {}
    hideAllViews();
    els.viewJoin.classList.remove("hidden");
  }

  els.joinForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    els.joinError.classList.add("hidden");
    const name = els.playerName.value.trim();
    if (name.length < 2 || name.length > 20) {
      els.joinError.textContent = "Please enter a name between 2 and 20 characters.";
      els.joinError.classList.remove("hidden");
      return;
    }
    els.joinBtn.disabled = true;
    try {
      const res = await fetch("/api/join", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      const data = await res.json();
      if (!res.ok) {
        els.joinError.textContent = data.detail || "Could not join right now.";
        els.joinError.classList.remove("hidden");
        return;
      }
      applyServerState(data);
      connectWebSocket();
    } catch (_) {
      els.joinError.textContent = "Could not reach the server. Check your connection.";
      els.joinError.classList.remove("hidden");
    } finally {
      els.joinBtn.disabled = false;
    }
  });

  els.retryBtn.addEventListener("click", () => {
    initSession();
  });

  // Keyboard navigation for options (1-6 and ArrowUp/ArrowDown)
  document.addEventListener("keydown", (e) => {
    if (!state || state.status !== "question" || !state.question) return;
    if (document.activeElement && ["INPUT", "TEXTAREA"].includes(document.activeElement.tagName)) {
      return;
    }
    const buttons = Array.from(els.qOptions.querySelectorAll(".option-btn"));
    if (!buttons.length) return;

    if (e.key >= "1" && e.key <= "6") {
      const idx = Number(e.key) - 1;
      if (idx < buttons.length && !buttons[idx].disabled) {
        handleSelectOption(idx);
      }
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const activeIdx = buttons.indexOf(document.activeElement);
      let nextIdx = 0;
      if (e.key === "ArrowDown") {
        nextIdx = activeIdx < 0 ? 0 : (activeIdx + 1) % buttons.length;
      } else {
        nextIdx = activeIdx <= 0 ? buttons.length - 1 : activeIdx - 1;
      }
      buttons[nextIdx].focus();
      e.preventDefault();
    }
  });

  // Light client-side deterrents (clearly documented as UX deterrents, not real security)
  els.viewQuestion.addEventListener("contextmenu", (e) => e.preventDefault());
  els.viewQuestion.addEventListener("copy", (e) => e.preventDefault());

  document.addEventListener("visibilitychange", () => {
    if (
      document.hidden &&
      state &&
      state.status === "question" &&
      state.question
    ) {
      fetch("/api/blur", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question_id: state.question.id }),
        keepalive: true,
      }).catch(() => {});
    } else if (!document.hidden && state) {
      // Refresh state on returning to tab
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "sync" }));
      }
    }
  });

  window.addEventListener("online", () => connectWebSocket());

  // Gentle rotating lobby microcopy
  setInterval(() => {
    if (!els.viewWaiting.classList.contains("hidden")) {
      waitingLineIdx = (waitingLineIdx + 1) % WAITING_LINES.length;
      els.waitingCopy.textContent = WAITING_LINES[waitingLineIdx];
    }
  }, 4500);

  initSession();
})();
