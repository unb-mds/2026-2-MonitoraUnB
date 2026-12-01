import { lerMotivo } from "../utils/storage.js";
import { iniciarReveals } from "../utils/animacoes.js";

const detalhe = lerMotivo();
const elemento = document.getElementById("motivo-detalhe");

if (elemento && detalhe) elemento.textContent = detalhe;

iniciarReveals();
