const button = document.querySelector("button");
const note = document.querySelector("#note");
button.addEventListener("click", () => {
  note.hidden = !note.hidden;
  button.setAttribute("aria-expanded", String(!note.hidden));
  button.textContent = note.hidden ? "Read a passage" : "Close passage";
});
