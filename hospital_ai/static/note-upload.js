const uploadForm = document.getElementById("note-upload");
const uploadFile = uploadForm.elements.file;
const uploadButton = uploadForm.querySelector('button[type="submit"]');
const uploadFilename = document.getElementById("upload-filename");

function showSelectedFile() {
  const file = uploadFile.files[0];
  uploadFilename.textContent = file ? file.name : "ファイルが選択されていません";
  uploadFilename.classList.toggle("muted", !file);
  uploadButton.disabled = !file;
}

uploadFilename.hidden = false;
showSelectedFile();
uploadFile.addEventListener("change", showSelectedFile);
window.addEventListener("pageshow", showSelectedFile);
