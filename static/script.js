let currentThreadId = localStorage.getItem("travel_thread_id") || null;
let latestAnswerMarkdown = "";
let waitingForApproval = false;

const AGENT_LABELS = {
  flight_agent: "✈️ Flight Agent",
  hotel_agent: "🏨 Hotel Agent",
  weather_agent: "🌦️ Weather Agent",
  budget_agent: "💰 Budget Agent",
  itinerary_agent: "🗓️ Itinerary Agent"
};

const PROGRESS_STEPS = [
  "Checking your request…",
  "Supervisor is choosing the agents…",
  "Agents are gathering flights, hotels and weather…",
  "Estimating the budget…",
  "Writing your itinerary…",
  "Almost there…"
];
let progressTimer = null;

function setPrompt(text) {
  const input = document.getElementById("userInput");
  input.value = text;
  document.getElementById("planner").scrollIntoView({ behavior: "smooth", block: "start" });
  input.focus({ preventScroll: true });
}

// Progress strip under the hero: 1 describe, 2 research, 3 review, 4 final.
function setStep(step) {
  document.querySelectorAll("#stepsList .step").forEach((item) => {
    const n = Number(item.dataset.step);
    item.classList.toggle("active", n === step);
    item.classList.toggle("done", n < step);
    if (n === step) {
      item.setAttribute("aria-current", "step");
    } else {
      item.removeAttribute("aria-current");
    }
  });
  const bar = document.getElementById("stepsBar");
  if (bar) {
    bar.style.width = `${step * 25}%`;
  }
}

function startProgress(mode) {
  const progress = document.getElementById("progressText");
  const steps = mode === "draft"
    ? PROGRESS_STEPS
    : ["Applying your review…", "Writing the final plan…", "Almost there…"];
  let index = 0;

  progress.textContent = steps[0];
  progress.classList.remove("hidden");
  clearInterval(progressTimer);
  progressTimer = setInterval(() => {
    index = Math.min(index + 1, steps.length - 1);
    progress.textContent = steps[index];
  }, 8000);
}

function stopProgress() {
  clearInterval(progressTimer);
  progressTimer = null;
  const progress = document.getElementById("progressText");
  progress.classList.add("hidden");
  progress.textContent = "";
}

// A full plan normally takes under a minute; stop waiting well before the
// user gives up so they get an explanation instead of an endless spinner.
const REQUEST_TIMEOUT_MS = 240000;

async function postJson(url, body) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);

  try {
    return await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: controller.signal
    });
  } catch (error) {
    if (error.name === "AbortError") {
      throw new Error("This is taking much longer than usual, so it was stopped. The server may be busy or waking up. Please try again in a minute.");
    }
    throw new Error("Could not reach the server. Check your connection and try again.");
  } finally {
    clearTimeout(timer);
  }
}

async function readJson(response) {
  try {
    return await response.json();
  } catch (error) {
    if ([502, 503, 504].includes(response.status)) {
      return { success: false, error: "The server is restarting or waking up. Please wait a minute and try again." };
    }
    return { success: false, error: `Server error (${response.status}). Please try again.` };
  }
}

function setLoading(isLoading, mode = "draft") {
  const sendBtn = document.getElementById("sendBtn");
  const btnText = document.getElementById("btnText");
  const btnLoader = document.getElementById("btnLoader");
  const approveBtn = document.getElementById("approveBtn");
  const reviseBtn = document.getElementById("reviseBtn");

  const btnLoadingText = document.getElementById("btnLoadingText");

  sendBtn.disabled = isLoading;
  approveBtn.disabled = isLoading;
  reviseBtn.disabled = isLoading;
  sendBtn.setAttribute("aria-busy", String(isLoading && mode === "draft"));

  if (isLoading && mode === "draft") {
    btnText.classList.add("hidden");
    btnLoader.classList.remove("hidden");
    btnLoadingText.textContent = "Generating draft";
  } else {
    btnText.classList.remove("hidden");
    btnLoader.classList.add("hidden");
    btnLoadingText.textContent = "";
  }

  if (isLoading) {
    startProgress(mode);
    if (mode !== "draft") {
      approveBtn.dataset.label = approveBtn.dataset.label || approveBtn.textContent.trim();
      approveBtn.textContent = "Generating…";
    }
  } else {
    stopProgress();
    if (approveBtn.dataset.label) {
      approveBtn.textContent = approveBtn.dataset.label;
    }
  }
}

function showError(message) {
  const errorBox = document.getElementById("errorBox");
  errorBox.textContent = message;
  errorBox.classList.remove("hidden");
  errorBox.scrollIntoView({ behavior: "smooth", block: "center" });
}

function hideError() {
  const errorBox = document.getElementById("errorBox");
  errorBox.classList.add("hidden");
  errorBox.textContent = "";
}

// ---------- Markdown table repair ----------
// Models sometimes write tables without the | --- | separator row. Markdown
// then shows the raw pipes as one long paragraph, so add the missing rows.
const TIME_SLOT = /^(early morning|morning|mid-?day|noon|late afternoon|afternoon|evening|night|breakfast|lunch|dinner|day\s*\d+)\b/i;

function isTableRow(line) {
  const text = line.trim();
  return text.length > 2 && text.startsWith("|") && text.endsWith("|");
}

function isSeparatorRow(line) {
  return /^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$/.test(line.trim());
}

function tableCells(line) {
  return line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim());
}

function repairMarkdownTables(markdown) {
  const lines = (markdown || "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    if (!isTableRow(lines[i])) {
      out.push(lines[i]);
      i += 1;
      continue;
    }

    let end = i;
    while (end < lines.length && isTableRow(lines[end])) end += 1;
    const block = lines.slice(i, end);

    // A table needs a blank line before it and after it.
    if (out.length && out[out.length - 1].trim() !== "") out.push("");

    if (block.some(isSeparatorRow)) {
      out.push(...block);
    } else {
      const first = tableCells(block[0]);
      const separator = "|" + " --- |".repeat(first.length);
      const looksLikeHeader =
        block.length > 1 &&
        !TIME_SLOT.test(first[0]) &&
        first.every((cell) => cell.length <= 24 && !/<br|•|\*\*/i.test(cell));

      if (looksLikeHeader) {
        out.push(block[0], separator, ...block.slice(1));
      } else {
        // No real header: add an empty one, removed again after rendering.
        out.push("|" + "   |".repeat(first.length), separator, ...block);
      }
    }

    if (end < lines.length && lines[end].trim() !== "") out.push("");
    i = end;
  }

  return out.join("\n");
}

function renderMarkdown(element, markdown) {
  // LLM output is untrusted: only render Markdown when it can be sanitised.
  if (typeof marked !== "undefined" && typeof DOMPurify !== "undefined") {
    element.innerHTML = DOMPurify.sanitize(marked.parse(repairMarkdownTables(markdown)));
    // Drop header rows that are empty (added by repairMarkdownTables).
    element.querySelectorAll("thead").forEach((head) => {
      if (!head.textContent.trim()) head.remove();
    });
    // Wrap tables so wide ones scroll sideways on small screens.
    element.querySelectorAll("table").forEach((table) => {
      const wrapper = document.createElement("div");
      wrapper.className = "table-wrap";
      table.parentNode.insertBefore(wrapper, table);
      wrapper.appendChild(table);
    });
  } else {
    element.textContent = markdown || "";
  }
}

function showWorkflow(data) {
  const section = document.getElementById("workflowSection");
  const reasoning = document.getElementById("supervisorReasoning");
  const chips = document.getElementById("agentChips");
  const guardrailBadge = document.getElementById("guardrailBadge");

  reasoning.textContent = data.supervisor_reasoning || "Supervisor routing completed.";
  chips.innerHTML = "";

  (data.selected_agents || []).forEach((agent) => {
    const chip = document.createElement("span");
    chip.className = "agent-chip";
    chip.textContent = AGENT_LABELS[agent] || agent;
    chips.appendChild(chip);
  });

  if (data.guardrail_allowed === false) {
    guardrailBadge.textContent = "Guardrail blocked";
    guardrailBadge.classList.add("blocked");
  } else {
    guardrailBadge.textContent = "Guardrail passed";
    guardrailBadge.classList.remove("blocked");
  }

  section.classList.remove("hidden");
}

function showResult(answer, threadId, isDraft = false, scroll = true) {
  latestAnswerMarkdown = answer || "";

  const resultSection = document.getElementById("resultSection");
  const resultBox = document.getElementById("resultBox");
  const threadInfo = document.getElementById("threadInfo");
  const resultTitle = document.getElementById("resultTitle");

  renderMarkdown(resultBox, latestAnswerMarkdown);
  threadInfo.textContent = `Thread ID: ${threadId}`;
  resultTitle.textContent = isDraft ? "Draft Travel Plan" : "Your Final AI Travel Plan";
  resultSection.classList.remove("hidden");

  if (scroll) {
    resultSection.scrollIntoView({
      behavior: "smooth",
      block: "start"
    });
    resultSection.focus({ preventScroll: true });
  }
}

function showApproval(data) {
  waitingForApproval = true;
  const section = document.getElementById("approvalSection");
  const approvalRequest = document.getElementById("approvalRequest");
  approvalRequest.textContent = data.approval_request ||
    "Approve the draft or provide feedback before the final plan is generated.";
  section.classList.remove("hidden");
}

function hideApproval() {
  waitingForApproval = false;
  document.getElementById("approvalSection").classList.add("hidden");
  document.getElementById("approvalFeedback").value = "";
}

async function sendMessage() {
  hideError();

  if (waitingForApproval &&
      !window.confirm("A draft is still waiting for your review. Discard it and start a new plan?")) {
    return;
  }

  const input = document.getElementById("userInput");
  const message = input.value.trim();

  if (!message) {
    showError("Please enter your travel request first.");
    return;
  }

  setLoading(true, "draft");
  setStep(2);

  try {
    const response = await postJson("/api/travel", {
      message: message,
      thread_id: currentThreadId
    });

    const data = await readJson(response);

    if (!response.ok || !data.success) {
      throw new Error(data.error || "Something went wrong.");
    }

    hideApproval();
    currentThreadId = data.thread_id;
    localStorage.setItem("travel_thread_id", currentThreadId);

    showWorkflow(data);

    if (data.requires_approval) {
      setStep(3);
      showResult(data.itinerary || data.answer, data.thread_id, true);
      showApproval(data);
    } else if (data.guardrail_allowed === false) {
      setStep(1);
      hideApproval();
      // The Execution Plan card already shows the "Guardrail blocked" badge and reason.
      document.getElementById("resultSection").classList.add("hidden");
      document.getElementById("workflowSection").scrollIntoView({ behavior: "smooth", block: "start" });
    } else {
      setStep(4);
      hideApproval();
      showResult(data.answer, data.thread_id, false);
    }
  } catch (error) {
    setStep(1);
    showError(error.message);
  } finally {
    setLoading(false, "draft");
  }
}

async function submitApproval(approved) {
  hideError();

  if (!currentThreadId || !waitingForApproval) {
    showError("There is no draft waiting for approval.");
    return;
  }

  const feedbackInput = document.getElementById("approvalFeedback");
  const feedback = feedbackInput.value.trim();

  if (!approved && !feedback) {
    showError("Please enter revision feedback before requesting changes.");
    feedbackInput.focus();
    return;
  }

  setLoading(true, "approval");

  try {
    const response = await postJson("/api/travel/approve", {
      thread_id: currentThreadId,
      approved: approved,
      feedback: feedback
    });

    const data = await readJson(response);

    if (!response.ok || !data.success) {
      throw new Error(data.error || "Could not resume the travel workflow.");
    }

    showWorkflow(data);
    hideApproval();
    setStep(4);
    showResult(data.answer, data.thread_id, false);
  } catch (error) {
    showError(error.message);
    // The draft can no longer be resumed (already finalised or lost on restart).
    if (/no longer waiting/i.test(error.message)) {
      hideApproval();
      setStep(1);
    }
  } finally {
    setLoading(false, "approval");
  }
}

function copyResult() {
  const resultBox = document.getElementById("resultBox");
  const text = resultBox.innerText;

  if (!text) {
    return;
  }

  navigator.clipboard.writeText(text)
    .then(() => {
      const copyBtn = document.querySelector(".copy-btn");
      const oldText = copyBtn.textContent;
      copyBtn.textContent = "Copied!";

      setTimeout(() => {
        copyBtn.textContent = oldText;
      }, 1400);
    })
    .catch(() => {
      showError("Could not copy result.");
    });
}

function downloadPDF() {
  const pdfContent = document.getElementById("pdfContent");

  if (!latestAnswerMarkdown || !pdfContent) {
    showError("No travel plan available to download.");
    return;
  }

  if (typeof html2pdf === "undefined") {
    showError("The PDF library could not be loaded. Check your connection and try again.");
    return;
  }

  const downloadBtn = document.querySelector(".download-btn");
  const oldText = downloadBtn.textContent;
  downloadBtn.textContent = "Preparing PDF...";
  downloadBtn.disabled = true;
  pdfContent.classList.add("exporting");

  const options = {
    margin: 0.5,
    filename: "ai-travel-plan.pdf",
    image: {
      type: "jpeg",
      quality: 0.98
    },
    html2canvas: {
      scale: 2,
      useCORS: true,
      backgroundColor: "#ffffff"
    },
    jsPDF: {
      unit: "in",
      format: "a4",
      orientation: "portrait"
    },
    pagebreak: {
      mode: ["css", "legacy"],
      avoid: ["h1", "h2", "h3", "tr", "li"]
    }
  };

  html2pdf()
    .set(options)
    .from(pdfContent)
    .save()
    .then(() => {
      pdfContent.classList.remove("exporting");
      downloadBtn.textContent = oldText;
      downloadBtn.disabled = false;
    })
    .catch(() => {
      pdfContent.classList.remove("exporting");
      downloadBtn.textContent = oldText;
      downloadBtn.disabled = false;
      showError("Could not download PDF.");
    });
}

document.addEventListener("keydown", function(event) {
  if (!(event.ctrlKey || event.metaKey) || event.key !== "Enter") {
    return;
  }

  if (event.target && event.target.id === "approvalFeedback") {
    event.preventDefault();
    submitApproval(false);
  } else if (event.target && event.target.id === "userInput") {
    event.preventDefault();
    sendMessage();
  }
});

async function checkHealth() {
  const pill = document.getElementById("statusPill");
  const text = document.getElementById("statusText");

  try {
    const response = await fetch("/health");
    const data = await readJson(response);
    pill.classList.remove("checking", "offline", "warning");

    if (!response.ok) {
      throw new Error("offline");
    }

    if (data.configured && data.configured.GROQ_API_KEY === false) {
      pill.classList.add("warning");
      text.textContent = "Missing API key";
      pill.title = "GROQ_API_KEY is not set on the server.";
    } else {
      text.textContent = "Online";
      pill.title = "";
    }
  } catch (error) {
    pill.classList.remove("checking", "warning");
    pill.classList.add("offline");
    text.textContent = "Offline";
  }
}

// Restore a draft that was waiting for approval when the page was refreshed.
async function restorePendingDraft() {
  if (!currentThreadId) {
    return;
  }

  try {
    const response = await fetch(`/api/travel/${encodeURIComponent(currentThreadId)}`);

    const data = await readJson(response);

    if (data.found === false) {
      localStorage.removeItem("travel_thread_id");
      currentThreadId = null;
      return;
    }

    if (!response.ok || !data.success || !data.requires_approval) {
      return;
    }

    showWorkflow(data);
    showResult(data.itinerary || data.answer, data.thread_id, true, false);
    showApproval(data);
    setStep(3);
  } catch (error) {
    // Restoring is optional; ignore network errors here.
  }
}

// ---------- Hero destination slider ----------
const HERO_SLIDES = [
  {
    place: "Tokyo",
    text: "Neon streets, quiet temples and the best food on earth. Let five AI agents plan flights, hotels, weather and budget for you.",
    prompt: "Plan a complete 7 days Japan trip from Bangladesh including flights, hotels and sightseeing under 2 lakhs."
  },
  {
    place: "Bali",
    text: "Rice terraces, cliff temples and island sunsets. Get a day-by-day plan that fits your budget.",
    prompt: "Plan a 6 days Bali, Indonesia trip from Dhaka with flights, beach hotels, temples and a budget estimate."
  },
  {
    place: "Dubai",
    text: "Skyline views, desert safaris and old souks. Compare flights and stays in one plan.",
    prompt: "Plan a 5 days Dubai trip from Dhaka with flights, hotels and sightseeing."
  },
  {
    place: "Bangkok",
    text: "Street food, golden temples and easy island hops. A budget-friendly plan in under a minute.",
    prompt: "Plan a 7 days Thailand trip from Bangladesh with budget hotels and sightseeing."
  }
];

let heroIndex = 0;
let heroTimer = null;
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

function showSlide(index) {
  const slides = document.querySelectorAll(".hero-slide");
  const dots = document.querySelectorAll(".hero-index button");
  const place = document.getElementById("heroPlace");
  if (!slides.length || !place) {
    return;
  }

  heroIndex = (index + HERO_SLIDES.length) % HERO_SLIDES.length;
  slides.forEach((slide, i) => slide.classList.toggle("is-active", i === heroIndex));
  dots.forEach((dot, i) => {
    dot.classList.toggle("is-active", i === heroIndex);
    if (i === heroIndex) {
      dot.setAttribute("aria-current", "true");
    } else {
      dot.removeAttribute("aria-current");
    }
  });

  place.classList.add("swap");
  setTimeout(() => {
    place.textContent = HERO_SLIDES[heroIndex].place;
    document.getElementById("heroText").textContent = HERO_SLIDES[heroIndex].text;
    place.classList.remove("swap");
  }, reduceMotion ? 0 : 250);
}

function startHeroTimer() {
  if (reduceMotion) {
    return;
  }
  clearInterval(heroTimer);
  heroTimer = setInterval(() => showSlide(heroIndex + 1), 7000);
}

function initHero() {
  const hero = document.querySelector(".hero");
  if (!hero) {
    return;
  }

  document.querySelectorAll(".hero-index button").forEach((dot) => {
    dot.addEventListener("click", () => {
      showSlide(Number(dot.dataset.slide));
      startHeroTimer();
    });
  });

  document.getElementById("heroPlanBtn").addEventListener("click", () => {
    setPrompt(HERO_SLIDES[heroIndex].prompt);
  });

  // Pause while the user is reading or using the hero.
  hero.addEventListener("mouseenter", () => clearInterval(heroTimer));
  hero.addEventListener("mouseleave", startHeroTimer);
  hero.addEventListener("focusin", () => clearInterval(heroTimer));
  hero.addEventListener("focusout", startHeroTimer);

  startHeroTimer();
}

function initNav() {
  const nav = document.querySelector(".site-nav");
  if (!nav) {
    return;
  }
  const update = () => nav.classList.toggle("scrolled", window.scrollY > 40);
  window.addEventListener("scroll", update, { passive: true });
  update();
}

initHero();
initNav();
checkHealth();
restorePendingDraft();
