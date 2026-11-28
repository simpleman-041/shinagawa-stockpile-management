(() => {
  "use strict";
  const actions = document.getElementById("report-actions");
  const download = document.getElementById("report-download");
  download.addEventListener("click", () => {
    const content = JSON.parse(document.getElementById("report-csv").textContent);
    const url = URL.createObjectURL(new Blob([content], {type: "text/csv;charset=utf-8"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = download.dataset.filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  document.getElementById("report-print").addEventListener("click", () => window.print());
  actions.hidden = false;
})();
