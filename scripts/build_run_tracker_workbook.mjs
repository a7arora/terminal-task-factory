import fs from "node:fs/promises";
import { SpreadsheetFile, Workbook } from "@oai/artifact-tool";

const outputPath = process.argv[2] || new URL("../taskforge-run-tracker.xlsx", import.meta.url).pathname;
const wb = Workbook.create();
const summary = wb.worksheets.add("Task Summary");
const runs = wb.worksheets.add("Stage Runs");
const rates = wb.worksheets.add("Rate Card");

for (const sheet of [summary, runs, rates]) sheet.showGridLines = false;
summary.tabColor = "#17365D";
runs.tabColor = "#548235";

const stages = "ABCDEFGHIJ".split("");
const summaryHeaders = ["Task ID", "Status", "Total Time (minutes)", "Total Cost (USD)"];
for (const stage of stages) summaryHeaders.push(`Stage ${stage} Time (minutes)`, `Stage ${stage} Cost (USD)`);
summary.getRange("A1").values = [["Terminal Task Factory — Run Tracker"]];
summary.getRange("A1").format = { font: { name: "Arial", size: 14, bold: true, color: "#17365D" } };
summary.getRange("A2").values = [["One row per tracked task. Stage totals include each recorded attempt, retry, reviewer, solver, judge, and reviser run."]];
summary.getRange("A2").format = { font: { name: "Arial", size: 10, italic: true, color: "#595959" } };
summary.getRangeByIndexes(4, 0, 1, summaryHeaders.length).values = [summaryHeaders];
summary.getRangeByIndexes(4, 0, 1, summaryHeaders.length).format = {
  fill: "#17365D", font: { name: "Arial", size: 10, bold: true, color: "#FFFFFF" },
  horizontalAlignment: "center", verticalAlignment: "center", wrapText: true,
};
summary.getRange("A5:X5").format.rowHeight = 34;
summary.freezePanes.freezeRows(5);
summary.getRange("A:A").format.columnWidth = 16;
summary.getRange("B:B").format.columnWidth = 17;
summary.getRange("C:D").format.columnWidth = 19;
for (let i = 0; i < stages.length; i++) {
  const col = 5 + i * 2;
  summary.getRangeByIndexes(0, col - 1, 1, 1).format.columnWidth = 17;
  summary.getRangeByIndexes(0, col, 1, 1).format.columnWidth = 16;
}

const ledgerHeaders = [
  "Task ID", "Task Folder Path", "Run ID", "Stage", "Attempt", "Status", "Started UTC", "Finished UTC",
  "Duration (minutes)", "Cost (USD)", "Provider", "Model", "Cost Basis", "Artifact Path", "Details",
];
runs.getRange("A1").values = [["Stage Runs — append-only detail"]];
runs.getRange("A1").format = { font: { name: "Arial", size: 14, bold: true, color: "#17365D" } };
runs.getRange("A2").values = [["TaskForge appends one row for each finished stage execution. The Task Summary tab rolls these rows up by Task ID."]];
runs.getRange("A2").format = { font: { name: "Arial", size: 10, italic: true, color: "#595959" } };
runs.getRangeByIndexes(4, 0, 1, ledgerHeaders.length).values = [ledgerHeaders];
runs.getRangeByIndexes(4, 0, 1, ledgerHeaders.length).format = {
  fill: "#548235", font: { name: "Arial", size: 10, bold: true, color: "#FFFFFF" },
  horizontalAlignment: "center", verticalAlignment: "center", wrapText: true,
};
runs.freezePanes.freezeRows(5);
const widths = [16, 68, 34, 10, 10, 16, 25, 25, 20, 17, 17, 24, 48, 55, 60];
widths.forEach((width, index) => runs.getRangeByIndexes(0, index, 1, 1).format.columnWidth = width);

rates.getRange("A1:D1").values = [["Model", "Effective date", "Rate card", "Source"]];
rates.getRange("A1:D1").format = { fill: "#17365D", font: { name: "Arial", size: 10, bold: true, color: "#FFFFFF" } };
rates.getRange("A2:D2").values = [[
  "GLM-5.3-Flash (Z.ai)", null,
  "Input $0.15/MTok; cached input $0.03/MTok; output $0.50/MTok",
  "https://docs.z.ai/guides/overview/pricing",
]];
rates.getRange("A2:D2").format = { font: { name: "Arial", size: 10, color: "#333333" }, wrapText: true, verticalAlignment: "center" };
rates.getRange("A2").format.columnWidth = 48;
rates.getRange("B2").format.columnWidth = 18;
rates.getRange("C2").format.columnWidth = 82;
rates.getRange("D2").format.columnWidth = 80;
rates.getRange("A4:D4").values = [["Cost method", "TaskForge uses GLM-5.3-Flash token usage and the Z.ai rate card. Stage I tracks solver, judge, and reviser work; Stage J tracks experience-card creation.", null, null]];
rates.getRange("A4:D4").format.wrapText = true;
rates.getRange("A4").format.columnWidth = 20;
rates.getRange("B4").format.columnWidth = 82;

wb.recalculate();
for (const [sheetName, range] of [["Task Summary", "A1:X7"], ["Stage Runs", "A1:O7"], ["Rate Card", "A1:D5"]]) {
  const preview = await wb.render({ sheetName, range, scale: 1, format: "png" });
  const bytes = new Uint8Array(await preview.arrayBuffer());
  const fileName = `/private/tmp/taskforge-${sheetName.toLowerCase().replaceAll(" ", "-")}.png`;
  await fs.writeFile(fileName, bytes);
}
const xlsx = await SpreadsheetFile.exportXlsx(wb);
await xlsx.save(typeof outputPath === "string" ? outputPath : outputPath.pathname);
