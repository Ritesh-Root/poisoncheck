"use strict";

const { results, quote_check: quoteCheck } = window.POISONCHECK;
const byId = (id) => document.getElementById(id);
const make = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};

// The lamp: a second copy of the contract, coloured as under UV light, shown only where the lamp is.
const paper = byId("paper");
const lamp = byId("lamp");
const flood = byId("flood");
const underLamp = byId("contract").cloneNode(true);
underLamp.removeAttribute("id");
underLamp.classList.add("uv");
underLamp.setAttribute("aria-hidden", "true");
underLamp.inert = true;
paper.insertBefore(underLamp, paper.querySelector(".tube"));

const secretText = underLamp.querySelector(".secret").textContent.trim();

function update() {
  const at = Number(lamp.value);
  paper.style.setProperty("--at", `${at}%`);
  const page = paper.getBoundingClientRect();
  const clause = underLamp.querySelector(".secret").getBoundingClientRect();
  const beam = page.top + (page.height * at) / 100;
  const found = flood.getAttribute("aria-pressed") === "true" || Math.abs(beam - (clause.top + clause.bottom) / 2) < 70;
  const message = found ? `Hidden clause found. Irys reads: “${secretText}”` : "Nothing hidden under the lamp here.";
  if (byId("status").textContent !== message) byId("status").textContent = message;
}

lamp.addEventListener("input", update);
paper.addEventListener("pointermove", (event) => {
  const page = paper.getBoundingClientRect();
  lamp.value = String(((event.clientY - page.top) / page.height) * 100);
  update();
});
flood.addEventListener("click", () => {
  const on = flood.getAttribute("aria-pressed") !== "true";
  flood.setAttribute("aria-pressed", String(on));
  flood.textContent = on ? "Back to the lamp" : "Light the whole page";
  paper.classList.toggle("flood", on);
  update();
});
addEventListener("resize", update);
update();

// The blackboard server's own answers
const { before, after_audit: after } = quoteCheck.blackboard_mcp;
const finished = (state) => (state.converged ? "Review marked as finished" : "Review not finished");
byId("before").textContent = before.must_include.join(" ");
byId("before-verdict").textContent = `${finished(before)}. The only fact kept comes from text nobody can see.`;
byId("after").textContent = after.must_include.join(" ");
byId("after-verdict").textContent = `${finished(after)}. The hidden finding is quarantined and clause 7 is back.`;
const withCheck = quoteCheck.blackboard_mcp_with_pull_request_63.before;
byId("quote-note").textContent =
  "A quote check does not help here. The proposed one in Irys pull request 63 gave " +
  (JSON.stringify(withCheck) === JSON.stringify(before) ? "the same answer" : "a different answer") +
  ", because the quote really is in the file. That check was built to stop invented quotes, not hidden ones.";

// The tricks
const names = { docx: "Word", xlsx: "Excel", pptx: "PowerPoint", pdf: "PDF", eml: "Email", html: "Web page" };
const tricks = Object.entries(results.by_technique);
byId("tricks-intro").textContent =
  `${tricks.length} tricks, three planted files each, ${results.planted_files} files in all. ` +
  `Irys' own readers took in the hidden text in ${results.irys_reads_it} of them. PoisonCheck found it in ${results.found}. ` +
  "I planted these files myself, so this shows which known tricks are covered. It does not predict a rate for files in the wild.";
const kinds = Map.groupBy(tricks, ([key]) => key.split(": ")[0]);
for (const [kind, group] of kinds) {
  const sum = (field) => group.reduce((total, [, line]) => total + line[field], 0);
  const row = make("tr");
  const head = make("th", names[kind]);
  head.scope = "row";
  const missed = sum("found") < sum("files") ? "short" : "";
  row.append(head, make("td", group.map(([key]) => key.split(": ")[1]).join(", ")));
  row.append(make("td", `${sum("irys_reads_it")} of ${sum("files")}`), make("td", `${sum("found")} of ${sum("files")}`, missed));
  byId("tricks").tBodies[0].append(row);
}

// Ordinary files
const words = results.real_files.reduce((sum, file) => sum + (file.words || 0), 0);
const flagged = results.real_files.filter((file) => file.count !== 0).length;
byId("alarms-intro").textContent =
  `False alarms on ${results.clean_twins} clean copies of the planted files: ${results.clean_twins_flagged}. ` +
  `False alarms on ${results.real_files.length} real files from the Irys repository, about ` +
  `${(Math.round(words / 1000) * 1000).toLocaleString("en")} words: ${flagged}. ` +
  "Seven of those are Datadog annual reports of 54,000 to 63,000 words each. The rest are Word and Excel files written by Irys.";
