import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { Demo } from "./ui/Demo";
import "./tokeny.css";

// Strona demonstracyjna nie wymaga sesji ani API.
const DEMO = /^\/demo\/?$/.test(window.location.pathname);

createRoot(document.getElementById("root")!).render(
  <StrictMode>{DEMO ? <Demo /> : <App />}</StrictMode>,
);
