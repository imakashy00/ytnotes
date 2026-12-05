document.addEventListener("alpine:init", () => {
  Alpine.data("landingDemo", () => ({
    question: "",
    messages: [],
    quill: null,
    init() {
      if (!window.Quill) return;
      this.quill = new Quill("#landingQuillEditor", {
        theme: "snow",
        modules: { toolbar: "#landingQuillToolbar" },
        placeholder: "Edit this sample note…",
      });
      this.quill.setContents({
        ops: [
          { insert: "Watch, understand, and take better notes.\n", attributes: { header: 1 } },
          { insert: "All in one workspace.\n", attributes: { header: 2, color: "#6d28d9" } },
          {
            insert:
              "Turn public YouTube videos and PDFs into structured notes. Edit everything in a rich-text editor, follow along with the source, and ask AI questions whenever you get stuck.\n\n",
          },
          { insert: "Start learning for free →\n", attributes: { bold: true, color: "#5d3fd3" } },
          { insert: "15-day free trial · No credit card required\n\n" },
          { insert: "Sample notes · edit this text to try Quill\n", attributes: { header: 2 } },
          { insert: "Cellular Respiration\n", attributes: { header: 3 } },
          { insert: "How cells convert glucose into usable energy.\n\n" },
          { insert: "Key idea\n", attributes: { bold: true } },
          { insert: "Cells break down glucose to produce ATP, the cell’s main energy source.\n\n" },
          { insert: "Main stages\n", attributes: { bold: true } },
          { insert: "Glycolysis" },
          { insert: "\n", attributes: { list: "ordered" } },
          { insert: "Krebs cycle" },
          { insert: "\n", attributes: { list: "ordered" } },
          { insert: "Electron transport chain" },
          { insert: "\n", attributes: { list: "ordered" } },
          { insert: "Most ATP is produced during electron transport.\n", attributes: { blockquote: true } },
        ],
      });
    },
    send() {
      const message = this.question.trim();
      if (!message) return;
      this.messages.push(message);
      this.question = "";
    },
  }));
});
