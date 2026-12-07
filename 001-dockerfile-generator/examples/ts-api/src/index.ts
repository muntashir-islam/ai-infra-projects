import Fastify from "fastify";

const app = Fastify({ logger: true });
const port = Number(process.env.PORT ?? 8080);

app.get("/", async () => ({ service: "ts-api", status: "ok" }));
app.get("/healthz", async () => "ok");

app.listen({ port, host: "0.0.0.0" });
