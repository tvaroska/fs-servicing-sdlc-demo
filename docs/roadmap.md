# Roadmap

Planned extensions for the FS Servicing showcase architecture.

## Near-Term Enhancements

1. **Additional Channel Adapters (`agents/gateway/adapters/`)**
   - Add signed webhook adapters for Slack Events API (`thread_ts` session correlation), inbound email (`In-Reply-To` / `References` threading), and SMS (`Twilio` / RCS) alongside the existing `WebAdapter`.

2. **Session Switcher & Request History Drawer in Web UI (`ui/`)**
   - Expose active customer `task_id` sessions and historical `ServiceRequest` status timelines directly in the Next.js UI so customers can switch between concurrent in-flight requests visually.

3. **Pluggable Durable Storage Backend (`agents/common/storage.py`)**
   - Extract a `StorageBackend` `Protocol` backed by SQLAlchemy 2.0 Core so deployments can switch seamlessly between local SQLite and Cloud SQL / PostgreSQL without changing Command Agent call sites.

4. **Streaming Task Events (SSE / A2A Streaming)**
   - Enable A2A `SendStreamingMessage` between the Channel Gateway, Command Agent, and Web UI to surface live progress steps (`Classifying request`, `Validating address`, `Awaiting confirmation`) during multi-hop turns.
