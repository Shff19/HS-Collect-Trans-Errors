import path from "node:path";
import { fileURLToPath } from "node:url";
import { createApp } from "./src/server/routes";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.PORT || 3000);
const HOST = "0.0.0.0";

const app = createApp(path.join(__dirname, "web"));

app.listen(PORT, HOST, () => {
  console.log(`Translation Errors server listening on http://${HOST}:${PORT}`);
});
