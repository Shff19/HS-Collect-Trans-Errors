import path from "node:path";
import { fileURLToPath } from "node:url";
import { createApp } from "./src/server/routes";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PORT = Number(process.env.PORT || 3000);
const HOST = "127.0.0.1";

const app = createApp(path.join(__dirname, "web"));

app.listen(PORT, HOST, () => {
  console.log(`Translation Errors · 临时演示（重启清空） http://${HOST}:${PORT}`);
  console.log("正式 SQLite 工作台请运行 python run.py 或 start.cmd。");
});
