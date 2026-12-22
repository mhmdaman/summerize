const RENDER_BACKEND = "https://summerize.onrender.com";
const isLocal = window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1";
const isRender = window.location.hostname.endsWith("onrender.com");
const API_BASE = isLocal || isRender ? "" : RENDER_BACKEND;
let detail = "standard";
let mode = "normal";
let summaryData = null;
let progressTimer = null;
let currentPercent = 0;

function stopProgressTimer() {
  if (progressTimer) {
    clearInterval(progressTimer);
    progressTimer = null;
  }
}

const EXAM_LABELS = {
  gate: "GATE EXAM",
  ktu: "KTU UNIVERSITY",
  upsc: "UPSC",
  neet: "NEET",
  jee: "JEE",
  keam: "KEAM",
};

function setMode(m) {
  mode = m;
  const sel = document.getElementById("modeSelect");
  if (sel) {
    sel.value = m;
    sel.classList.toggle("exam-active", m !== "normal");
  }
}

function setDetail(d) {
  detail = d;
  document.querySelectorAll("#pill-brief, #pill-standard, #pill-deep").forEach(p => p.classList.remove("active"));
  document.getElementById("pill-" + d).classList.add("active");
}

function showStatus(msg, percent = null) {
  const el = document.getElementById("status");
  if (percent !== null) {
    currentPercent = Math.max(currentPercent, Math.min(100, Math.round(percent)));
  }
  const pctText = `${currentPercent}%`;
  const fillClass = mode !== "normal" ? "progress-fill progress-gate" : "progress-fill";

  el.className = "status-bar";
  el.innerHTML = `
    <div class="status-top">
      <div class="status-msg"><div class="spinner"></div><span>${esc(msg)}</span></div>
      <span class="progress-pct" id="progressPct">${pctText}</span>
    </div>
    <div class="progress-track">
      <div class="${fillClass}" id="progressFill" style="width:${currentPercent}%"></div>
    </div>`;
  document.getElementById("error").className = "hidden";
}

function updateProgressUI(percent, msg) {
  currentPercent = Math.max(currentPercent, Math.min(100, Math.round(percent)));
  const fill = document.getElementById("progressFill");
  const pct = document.getElementById("progressPct");
  const msgEl = document.querySelector("#status .status-msg span");
  if (!fill || !pct || !msgEl) {
    showStatus(msg, currentPercent);
    return;
  }
  fill.style.width = `${currentPercent}%`;
  pct.textContent = `${currentPercent}%`;
  if (msg) msgEl.textContent = msg;
}

function estimateSeconds(wordCount) {
  const baseTable = {
    normal: { brief: 14, standard: 22, deep: 32 },
    exam: { brief: 22, standard: 34, deep: 48 },
  };
  const bucket = mode === "normal" ? "normal" : "exam";
  const base = (baseTable[bucket] && baseTable[bucket][detail]) || 24;
  const wordBonus = wordCount ? Math.min(25, Math.round(wordCount / 450)) : 0;
  return base + wordBonus;
}

function formatTimeLeft(seconds) {
  if (seconds <= 0) return "finishing up...";
  if (seconds >= 60) {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return secs > 0 ? `${mins} min ${secs} sec left` : `${mins} min left`;
  }
  return `${seconds} sec left`;
}

function startGeneratingTicker(baseMsg, wordCount = 0) {
  stopProgressTimer();
  const startedAt = Date.now();
  const totalEstSec = estimateSeconds(wordCount);

  updateProgressUI(currentPercent, `${baseMsg} • ${formatTimeLeft(totalEstSec)}`);

  progressTimer = setInterval(() => {
    const elapsed = (Date.now() - startedAt) / 1000;
    const remaining = Math.max(0, Math.ceil(totalEstSec - elapsed));
    // Smoothly track percentage against the estimated time, capping at 94% until complete
    const target = Math.min(94, Math.round(45 + 49 * Math.min(elapsed / totalEstSec, 0.99)));
    if (target > currentPercent) {
      currentPercent = target;
    }
    updateProgressUI(currentPercent, `${baseMsg} • ${formatTimeLeft(remaining)}`);
  }, 500);
}

function showError(msg) {
  stopProgressTimer();
  currentPercent = 0;
  const el = document.getElementById("error");
  el.className = "error-bar";
  el.textContent = "× " + msg;
  document.getElementById("status").className = "hidden";
}

function hideStatus() {
  stopProgressTimer();
  document.getElementById("status").className = "hidden";
}

function switchTab(tab) {
  document.querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
  document.getElementById("tab-" + tab).classList.add("active");
  document.querySelectorAll(".pane").forEach(p => p.classList.remove("active"));
  document.getElementById("pane-" + tab).classList.add("active");
}

async function summarize() {
  const url = document.getElementById("urlInput").value.trim();
  const manualTranscriptEl = document.getElementById("transcriptInput");
  const manualTranscript = manualTranscriptEl ? manualTranscriptEl.value.trim() : "";
  if (!url) return showError("Paste a YouTube URL first.");

  stopProgressTimer();
  currentPercent = 0;
  let tickerStarted = false;
  document.getElementById("btn").disabled = true;
  document.getElementById("result").innerHTML = "";
  showStatus("Starting...", 2);

  try {
    const startRes = await fetch(`${API_BASE}/summarize/start`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, detail, mode, manualTranscript: manualTranscript || null })
    });

    if (!startRes.ok) {
      let errMsg = `Server error (${startRes.status})`;
      try {
        const err = await startRes.json();
        errMsg = err.detail || errMsg;
      } catch (_) {}
      throw new Error(errMsg);
    }

    const { jobId } = await startRes.json();
    let finalData = null;
    let consecutiveNetErrors = 0;

    while (!finalData) {
      await new Promise(r => setTimeout(r, 1200));

      let statusData;
      try {
        const pollRes = await fetch(`${API_BASE}/summarize/status/${jobId}`);
        if (!pollRes.ok) {
          let errMsg = `Server error (${pollRes.status})`;
          try {
            const err = await pollRes.json();
            errMsg = err.detail || errMsg;
          } catch (_) {}
          if (pollRes.status === 404) throw new Error(errMsg);
          throw new Error(errMsg);
        }
        statusData = await pollRes.json();
        consecutiveNetErrors = 0;
      } catch (pollErr) {
        if (pollErr.message && pollErr.message.includes("Job expired")) {
          throw pollErr;
        }
        consecutiveNetErrors++;
        if (consecutiveNetErrors >= 6) {
          throw pollErr;
        }
        continue;
      }

      if (statusData.error) {
        throw new Error(statusData.error);
      }

      if (typeof statusData.percent === "number" && !tickerStarted) {
        updateProgressUI(statusData.percent, statusData.stage || "Working...");
      }

      if (statusData.generating && !tickerStarted) {
        tickerStarted = true;
        startGeneratingTicker(
          statusData.stage || "Transcribinggg & writing your notes ✨",
          statusData.wordCount || 0
        );
      }

      if (statusData.done && statusData.result) {
        finalData = statusData.result;
        break;
      }
    }

    stopProgressTimer();
    updateProgressUI(100, "Complete!");
    summaryData = finalData.summary;
    setTimeout(() => {
      hideStatus();
      render(finalData);
    }, 250);
  } catch (e) {
    showError(e.message);
  } finally {
    stopProgressTimer();
    document.getElementById("btn").disabled = false;
  }
}
function downloadPDF() {
    window.print();
  }

function render(data) {
    const s = data.summary;
  
    function formatBold(text) {
      return esc(text).replace(/\*\*(.*?)\*\*/g, "<strong>$1</strong>");
    }

    const asArray = (v) => (Array.isArray(v) ? v : []);
    const examLabel = EXAM_LABELS[data.mode] || "";
    const isExam = Boolean(examLabel);
    const pyqs = asArray(s.previousYearQuestions);
    const formulaSheet = asArray(s.formulaSheet);

    const ti = data.transcriptInfo || {};
    const metaBadges = [];
    if (ti.durationLabel && ti.durationLabel !== "Unknown") metaBadges.push(ti.durationLabel);
    if (ti.wordCount) metaBadges.push(`${ti.wordCount.toLocaleString()} words`);
    const transcriptWarning = ti.available === false
      ? `<div class="no-print" style="margin:0.75rem 1.25rem 0;padding:8px 12px;border-left:3px solid #e9a800;background:#fffbeb;border-radius:0 6px 6px 0;font-size:13px;">
           ⚠️ No transcript was available${ti.reason ? ` (${esc(ti.reason)})` : ""} — notes were generated from the video title and channel.<br/>
           <strong>Free fix:</strong> Open <em>"Optional: Paste YouTube transcript"</em> above, paste the transcript from YouTube ("Show transcript"), and click Summarize again.
         </div>`
      : "";

    const renderWorkedExample = (we) => {
      if (!we || !we.problem) return "";
      const steps = Array.isArray(we.steps) ? we.steps : [];
      return `
        <div class="worked-box">
          <div class="box-label worked-label">Worked-Out Problem (Step-by-Step)</div>
          <div class="worked-problem">${formatBold(we.problem)}</div>
          ${we.given ? `<div class="worked-given"><strong>Given:</strong> ${formatBold(we.given)}</div>` : ""}
          ${steps.length ? `<ol class="worked-steps">${steps.map(st => `<li>${formatBold(st)}</li>`).join("")}</ol>` : ""}
          ${we.finalAnswer ? `<div class="worked-answer"><strong>Answer:</strong> ${formatBold(we.finalAnswer)}</div>` : ""}
          ${we.shortcut ? `<div class="worked-shortcut"><strong>GATE Shortcut:</strong> ${formatBold(we.shortcut)}</div>` : ""}
        </div>`;
    };

    const renderQuestionBadges = (item) => {
      const chips = [];
      if (item.year) chips.push(`<span class="q-chip q-year">${esc(item.year)}</span>`);
      if (item.type) chips.push(`<span class="q-chip q-type">${esc(item.type)}</span>`);
      if (item.difficulty) chips.push(`<span class="q-chip q-diff">${esc(item.difficulty)}</span>`);
      return chips.length ? `<div class="q-meta">${chips.join("")}</div>` : "";
    };

    const renderOptions = (options) => {
      if (!Array.isArray(options) || !options.length) return "";
      return `<ul class="q-options">${options.map(opt => `<li>${formatBold(opt)}</li>`).join("")}</ul>`;
    };
  
    document.getElementById("result").innerHTML = `
      <div class="result-card">
        <div class="pdf-watermark" aria-hidden="true">
          <pre class="pdf-duck">    ___
 __(¬■_■)&gt;
\\ &lt;_.  )
 \`--- - '</pre>
          <span class="pdf-wm-text">grumpyduck</span>
        </div>
        <div class="result-header">
          <img class="thumb" src="${data.thumbnail}" alt="thumbnail" onerror="this.style.display='none'" />
          <div>
            <div class="video-title">${isExam ? `<span class="gate-badge">${esc(examLabel)}</span> ` : ""}${esc(s.title)}</div>
            <div class="video-channel">${esc(data.meta.channel)}${metaBadges.length ? ` • ${esc(metaBadges.join(" • "))}` : ""}</div>
          </div>
        </div>
        ${transcriptWarning}
        <div class="tabs">
          <div class="tab active" id="tab-notes" onclick="switchTab('notes')">Study Notes</div>
          ${pyqs.length ? `<div class="tab" id="tab-pyq" onclick="switchTab('pyq')">${esc(examLabel || "Exam")} PYQs (${pyqs.length})</div>` : ""}
          <div class="tab" id="tab-summary" onclick="switchTab('summary')">Quick Revision</div>
          <div class="tab" id="tab-questions" onclick="switchTab('questions')">Practice Q&A</div>
        </div>
        <div class="tab-content">
  
          <div class="pane active" id="pane-notes">
            <div class="tldr">${formatBold(s.introduction)}</div>
  
            ${asArray(s.sections).map(sec => `
              <div style="margin-top:1.5rem;">
                <div class="section-label">${esc(sec.heading)}</div>
                ${asArray(sec.subsections).map(sub => `
                  <div class="sub-card">
                    <div style="font-size:15px;font-weight:700;margin-bottom:8px;">${esc(sub.subheading)}</div>
                    <div style="font-size:14px;line-height:1.8;">${formatBold(sub.content)}</div>

                    ${sub.whyItWorks ? `
                      <div class="why-box">
                        <div class="box-label why-label">Why It Works (Intuition)</div>
                        <div style="font-size:13px;margin-top:4px;line-height:1.65;">${formatBold(sub.whyItWorks)}</div>
                      </div>` : ""}
  
                    ${Array.isArray(sub.keyTerms) && sub.keyTerms.length ? `
                      <div style="margin-top:10px;">
                        <span class="box-label" style="color:#666;">Key Terms & Formulas</span>
                        <ul style="margin-top:6px;padding-left:16px;">
                          ${sub.keyTerms.map(t => `<li style="font-size:13px;margin-bottom:4px;">${formatBold(t)}</li>`).join("")}
                        </ul>
                      </div>` : ""}
  
                    ${sub.example ? `
                      <div style="margin-top:10px;padding:8px 12px;border-left:3px solid #378add;background:#f0f6ff;border-radius:0 6px 6px 0;">
                        <span class="box-label" style="color:#1a5fb4;">Example / Analogy</span>
                        <div style="font-size:13px;margin-top:4px;line-height:1.6;">${formatBold(sub.example)}</div>
                      </div>` : ""}

                    ${renderWorkedExample(sub.workedExample)}
  
                    ${sub.mnemonic ? `
                      <div style="margin-top:10px;padding:8px 12px;border-left:3px solid #e9a800;background:#fffbeb;border-radius:0 6px 6px 0;">
                        <span class="box-label" style="color:#92600a;">Memory Trick</span>
                        <div style="font-size:13px;margin-top:4px;line-height:1.6;">${formatBold(sub.mnemonic)}</div>
                      </div>` : ""}
  
                    ${sub.examQuestion ? `
                      <div style="margin-top:10px;padding:8px 12px;border-left:3px solid #2a9d5c;background:#f0faf5;border-radius:0 6px 6px 0;">
                        <span class="box-label" style="color:#1e7a3c;">Exam Trap Check</span>
                        <div style="font-size:13px;margin-top:4px;line-height:1.6;font-style:italic;">${formatBold(sub.examQuestion)}</div>
                      </div>` : ""}
                  </div>
                `).join("")}
              </div>
            `).join("")}

            ${formulaSheet.length ? `
              <div style="margin-top:1.5rem;" class="avoid-break">
                <div class="section-label">Formula & Trap Sheet</div>
                <div class="formula-list">
                  ${formulaSheet.map(f => `
                    <div class="formula-card">
                      <div class="formula-name">${esc(f.name)}</div>
                      <div class="formula-expr">${formatBold(f.formula)}</div>
                      ${f.whenToUse ? `<div class="formula-meta"><strong>Use when:</strong> ${formatBold(f.whenToUse)}</div>` : ""}
                      ${f.trap ? `<div class="formula-trap"><strong>Trap:</strong> ${formatBold(f.trap)}</div>` : ""}
                    </div>
                  `).join("")}
                </div>
              </div>` : ""}
  
            ${Array.isArray(s.commonMistakes) && s.commonMistakes.length ? `
              <div style="margin-top:1.5rem;" class="avoid-break">
                <div class="section-label">Common Mistakes & GATE Traps</div>
                <ul style="padding-left:16px;">
                  ${s.commonMistakes.map(m => `<li style="font-size:14px;margin-bottom:6px;line-height:1.6;">${formatBold(m)}</li>`).join("")}
                </ul>
              </div>` : ""}
  
            <button class="copy-btn no-print" onclick="copyText()">Copy notes to clipboard</button>
            <button class="copy-btn no-print" onclick="downloadPDF()">Download as PDF</button>
          </div>

          ${pyqs.length ? `
          <div class="pane" id="pane-pyq">
            <div class="section-label">Previous Year & GATE-Style Questions</div>
            <p class="pyq-note">Questions marked <strong>GATE-Style (PYQ Pattern)</strong> mirror real exam difficulty and format without guessing an uncertain year.</p>
            ${pyqs.map((item, i) => `
              <div class="question-card avoid-break">
                ${renderQuestionBadges(item)}
                <div style="font-size:14px;font-weight:700;margin-bottom:6px;">PYQ ${i + 1}. ${formatBold(item.question)}</div>
                ${renderOptions(item.options)}
                <div class="q-solution">
                  <div style="margin-bottom:4px;"><strong>Answer:</strong> ${formatBold(item.answer)}</div>
                  <div><strong>Step-by-Step Solution:</strong> ${formatBold(item.solution)}</div>
                </div>
              </div>
            `).join("")}
          </div>` : ""}

          <div class="pane" id="pane-summary">
            <div class="section-label">Key Concepts</div>
            <ul style="padding-left:16px;margin-bottom:1.25rem;">
              ${asArray(s.keyConceptsSummary).map(c => `<li style="font-size:14px;margin-bottom:6px;line-height:1.6;">${formatBold(c)}</li>`).join("")}
            </ul>
            <div class="section-label">Quick Revision</div>
            <div class="tldr">${formatBold(s.quickRevisionSummary)}</div>
          </div>
  
          <div class="pane" id="pane-questions">
            <div class="section-label">${isExam ? `${esc(examLabel)}-Level Practice Set` : "Practice Q&A"}</div>
            ${asArray(s.practiceQuestions).map((item, i) => `
              <div class="question-card avoid-break">
                ${renderQuestionBadges(item)}
                <div style="font-size:14px;font-weight:700;margin-bottom:6px;">Q${i+1}. ${formatBold(item.q)}</div>
                ${renderOptions(item.options)}
                <div class="q-solution">${formatBold(item.a)}</div>
              </div>
            `).join("")}
          </div>
  
        </div>
      </div>`;
  }

function esc(str) {
  return String(str || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}

function copyText() {
  if (!summaryData) return;
  const s = summaryData;
  const lines = [];
  if (s.title) lines.push(s.title, "");
  if (s.introduction) lines.push(s.introduction, "");
  for (const sec of s.sections || []) {
    lines.push(`## ${sec.heading}`);
    for (const sub of sec.subsections || []) {
      lines.push(`### ${sub.subheading}`, sub.content || "");
      if (sub.whyItWorks) lines.push(`Why It Works: ${sub.whyItWorks}`);
      if (sub.keyTerms && sub.keyTerms.length) {
        lines.push("Key Terms:", ...sub.keyTerms.map(t => `- ${t}`));
      }
      if (sub.example) lines.push(`Example: ${sub.example}`);
      if (sub.workedExample && sub.workedExample.problem) {
        const we = sub.workedExample;
        lines.push(`Worked Problem: ${we.problem}`);
        if (we.given) lines.push(`Given: ${we.given}`);
        if (Array.isArray(we.steps)) we.steps.forEach((st, i) => lines.push(`  ${i + 1}. ${st}`));
        if (we.finalAnswer) lines.push(`Answer: ${we.finalAnswer}`);
        if (we.shortcut) lines.push(`GATE Shortcut: ${we.shortcut}`);
      }
      if (sub.mnemonic) lines.push(`Memory Trick: ${sub.mnemonic}`);
      if (sub.examQuestion) lines.push(`Exam Trap Check: ${sub.examQuestion}`);
      lines.push("");
    }
  }
  if (s.formulaSheet && s.formulaSheet.length) {
    lines.push("## Formula & Trap Sheet");
    for (const f of s.formulaSheet) {
      lines.push(`- ${f.name}: ${f.formula}` + (f.whenToUse ? ` (When: ${f.whenToUse})` : "") + (f.trap ? ` [Trap: ${f.trap}]` : ""));
    }
    lines.push("");
  }
  if (s.commonMistakes && s.commonMistakes.length) {
    lines.push("## Common Mistakes", ...s.commonMistakes.map(m => `- ${m}`), "");
  }
  if (s.previousYearQuestions && s.previousYearQuestions.length) {
    lines.push("## GATE PYQs & Exam-Style Questions");
    s.previousYearQuestions.forEach((item, i) => {
      const tag = [item.year, item.type, item.difficulty].filter(Boolean).join(" | ");
      lines.push(`PYQ ${i + 1}${tag ? ` [${tag}]` : ""}: ${item.question}`);
      if (Array.isArray(item.options)) item.options.forEach(o => lines.push(`  ${o}`));
      lines.push(`Answer: ${item.answer}`, `Solution: ${item.solution}`, "");
    });
  }
  if (s.keyConceptsSummary && s.keyConceptsSummary.length) {
    lines.push("## Key Concepts", ...s.keyConceptsSummary.map(c => `- ${c}`), "");
  }
  if (s.quickRevisionSummary) {
    lines.push("## Quick Revision", s.quickRevisionSummary, "");
  }
  if (s.practiceQuestions && s.practiceQuestions.length) {
    lines.push("## Practice Q&A");
    s.practiceQuestions.forEach((item, i) => {
      const tag = [item.type, item.difficulty].filter(Boolean).join(" | ");
      lines.push(`Q${i + 1}${tag ? ` [${tag}]` : ""}. ${item.q}`);
      if (Array.isArray(item.options)) item.options.forEach(o => lines.push(`  ${o}`));
      lines.push(`A: ${item.a}`, "");
    });
  }
  navigator.clipboard.writeText(lines.join("\n")).then(() => {
    const b = document.querySelector(".copy-btn");
    if (b) {
      b.textContent = "Copied!";
      setTimeout(() => b.textContent = "Copy notes to clipboard", 1800);
    }
  });
}

document.addEventListener("DOMContentLoaded", () => {
  // Silently wake up the Render backend as soon as the page opens on Netlify
  if (API_BASE) {
    fetch(`${API_BASE}/health`).catch(() => {});
  }
  document.getElementById("urlInput").addEventListener("keydown", e => {
    if (e.key === "Enter") summarize();
  });
});