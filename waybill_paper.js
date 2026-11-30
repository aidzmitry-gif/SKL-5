(() => {
  const choice = document.getElementById("paper-layout");
  const paper = document.querySelector(".paper-document");
  const container = document.querySelector(".paper-appendices");
  const template = document.getElementById("paper-appendix-template");
  const rows = [...paper.querySelectorAll(".paper-inline-rows tr")];
  const integer = new Intl.NumberFormat("ru-RU");

  function format(value) {
    const absolute = value < 0n ? -value : value;
    return (value < 0n ? "−" : "") + integer.format(absolute / 100n)
      + "," + String(absolute % 100n).padStart(2, "0");
  }

  function sheet(selected, last, label) {
    const page = template.content.firstElementChild.cloneNode(true);
    page.querySelector(".paper-page-number").textContent = label;
    const body = page.querySelector("tbody");
    const subtotal = page.querySelector(".paper-subtotal");
    const columns = ["quantity", "net", "tax", "gross"];
    for (const [index, key] of columns.entries()) {
      subtotal.cells[[2, 4, 6, 7][index]].textContent =
        format(selected.reduce((sum, row) => sum + BigInt(row.dataset[key]), 0n));
    }
    selected.forEach(row => body.insertBefore(row.cloneNode(true), subtotal));
    if (!last) page.querySelectorAll(".paper-grand, .paper-final").forEach(value => value.remove());
    return page;
  }

  function render() {
    const append = choice.value === "appendix";
    document.body.classList.toggle("show-appendix", append);
    paper.classList.toggle("paper-appendix-mode", append);
    container.replaceChildren();
    if (!append) return;

    const ruler = document.createElement("div");
    ruler.className = "paper-ruler";
    ruler.setAttribute("aria-hidden", "true");
    document.body.append(ruler);
    const limit = ruler.getBoundingClientRect().height - 2;
    const groups = [];
    try {
      let start = 0;
      while (start < rows.length) {
        let end = Math.min(start + 18, rows.length);
        while (end > start + 1) {
          ruler.replaceChildren(sheet(rows.slice(start, end), true, "Страница 999 из 999"));
          if (ruler.firstElementChild.getBoundingClientRect().height <= limit) break;
          end--;
        }
        groups.push(rows.slice(start, end));
        start = end;
      }
    } finally {
      ruler.remove();
    }
    groups.forEach((group, index) => container.append(
      sheet(group, index + 1 === groups.length, `Страница ${index + 1} из ${groups.length}`),
    ));
    paper.querySelector(".paper-appendix-count").textContent = String(groups.length);
  }

  choice.addEventListener("change", render);
  document.getElementById("print").addEventListener("click", () => window.print());
  window.addEventListener("beforeprint", render);
  render();
})();
