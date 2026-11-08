# Demo Guide

A step-by-step walkthrough of the FS Servicing platform. Follow along to see the AI agents in action.

## 1. Start the Platform

You'll need Python 3.12+ with [uv](https://docs.astral.sh/uv/), Node.js 22+, and Google Cloud credentials for the Gemini platform (`gemini-3.8-flash`).

```bash
# Install dependencies
uv sync --extra dev
(cd ui && npm install)

# Start all services (registry, agents, command agent, gateway, UI)
bash scripts/run_all.sh
```

Wait for all health checks to pass. You should see all services report as ready:

| Service | URL |
|---------|-----|
| Agent Registry | http://localhost:8000 |
| Command Agent | http://localhost:8100 |
| Address Change Agent | http://localhost:8201 |
| Mail Hold Agent | http://localhost:8202 |
| New Account Agent | http://localhost:8203 |
| Close Account Agent | http://localhost:8204 |
| Channel Gateway | http://localhost:8300 |
| Web UI | http://localhost:3000 |

## 2. Check the Agent Registry

Before using the platform, verify that all agents registered successfully. Open http://localhost:8000/agents in your browser. You should see 4 agents listed, all with status "available":

![Agent Registry JSON](images/01-agent-registry.png)

| Agent | Risk Level | What It Does |
|-------|-----------|-------------|
| address_change | low | Updates a customer's address |
| mail_hold | low | Places a temporary hold on mail delivery |
| open_new_account | high | Opens a new checking or savings account |
| close_account | high | Closes an existing account |

This registry is the central directory. Agents register themselves here when they start, and the command agent checks here to know what services are available.

## 3. Log In

Open http://localhost:3000 and log in with one of these demo accounts:

![Login Page](images/02-login-page.png)

| Username | Password | Who They Are |
|----------|----------|-------------|
| `jsmith` | `password123` | John Smith — 2 addresses, 2 bank accounts |
| `mjones` | `password123` | Maria Jones — 1 address, 1 bank account |
| `bwilson` | `password123` | Bob Wilson — 2 addresses, 3 bank accounts |

After logging in, you'll see a **Chat** tab and a **Services** tab.

![Chat Tab](images/03-chat-tab.png)

## 4. Try It: Chat with the AI (Low-Risk Requests)

The Chat tab lets you describe what you need in everyday language. The AI understands your request and handles it automatically.

### Address Change

Type this in the chat:

> I moved to 742 Evergreen Ter, Springfield, IL 62704. Please update my address starting March 1st.

**What happens behind the scenes:**
1. The command agent (AI) reads your message
2. It recognizes this as an address change request
3. It extracts the address details and effective date
4. It sends the request to the Address Change agent
5. You see a confirmation with the updated address

![Address Change Chat](images/04-address-change-chat.png)

### Mail Hold

Try this:

> I'm going on vacation. Hold my mail from April 1 to April 15.

The AI classifies this as a mail hold request, extracts the dates, and processes it.

![Mail Hold Chat](images/05-mail-hold-chat.png)

### Handling Vague Requests

Now try something incomplete:

> I need to change my address

The AI will ask follow-up questions — "What is your new address?" and "When should it take effect?" — before processing. Reply in the chat to provide the missing details. This shows how the system handles natural, multi-turn conversations.

![Vague Request Follow-up](images/06-vague-request.png)

## 5. Try It: High-Risk Requests (Confirmation Required)

Some actions are too important to process without explicit confirmation. When you submit a high-risk request via chat, the system shows you exactly what it understood and asks you to review before proceeding.

### Open a New Account

Type:

> I'd like to open a new savings account with a $500 deposit

**What happens:**
1. The AI recognizes this as a high-risk request (opening an account)
2. It extracts the details: savings account, $500 deposit
3. Instead of processing immediately, it shows a **confirmation form**
4. You review the pre-filled form, edit if needed, and click **Approve**
5. Only then does the system proceed to open the account

![Open Account Approval Form](images/07-open-account-approval.png)

After clicking **Approve**, the account is created:

![Open Account Approved](images/08-open-account-approved.png)

### Close an Account

Type:

> I want to close my checking account ACC-1001, I'm moving to another bank

The same confirmation flow applies — the AI shows you what it's about to do and waits for your approval.

![Close Account Approval Form](images/09-close-account-approval.png)

## 6. Try It: Service Forms (Structured Input)

Click the **Services** tab. You'll see cards for each available service, loaded dynamically from the agent registry.

![Services Tab](images/10-services-tab.png)

1. Click any service card (e.g., **Address Change**)
2. A form appears with the exact fields the agent needs
3. Fill in the fields and submit

![Service Form](images/11-service-form.png)

**Key differences from chat:**
- Form submissions go straight to the agent — no AI interpretation needed
- Even high-risk services (like Open Account) skip the confirmation step when submitted via form, because you're already providing explicit, structured input
- Notice the risk badges on each card: low-risk services show a gray badge, high-risk show red

## 7. Try It: Agent Discovery (Plug-and-Play)

The platform discovers agents dynamically. To see this in action:

1. **Stop an agent** — kill the Address Change agent process (or its Docker container)
2. **Wait about 60 seconds** — the registry notices the agent stopped sending "I'm alive" heartbeats
3. **Check the registry** — refresh http://localhost:8000/agents. The stopped agent now shows as "unavailable"
4. **Check the UI** — the Services tab no longer shows that agent
5. **Try a chat request** — ask for an address change. The AI will let you know that service is currently unavailable
6. **Restart the agent** — it re-registers itself and becomes available again

This demonstrates the platform's plug-and-play design: adding or removing services requires no code changes — just deploy or shut down an agent process.

## 8. Try It: Concurrent Requests (Multi-Session)

The platform supports multiple active requests per customer. Each request gets its own independent conversation — no more waiting for one to finish before starting another.

### Two Requests at Once

Open two terminal windows (or use curl) to simulate a customer with two needs:

**Terminal 1 — address change:**

```bash
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"I moved to 742 Evergreen Ter, Springfield, IL 62704","channel":"web","channel_user_id":"session_jsmith"}'
```

Note the `task_id` in the response (e.g. `"task_id": "aaa-111"`).

**Terminal 2 — mail hold (no task_id = new session):**

```bash
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"Hold my mail from April 1 to April 15","channel":"web","channel_user_id":"session_jsmith"}'
```

You get a **different** `task_id` — the two requests are independent conversations with separate AI context.

### Continuing a Conversation

The web UI automatically passes `task_id` from each response into the next message. To simulate this with curl:

```bash
# Step 1 — start an address change
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"change my address","channel":"web","channel_user_id":"session_jsmith"}'
# Response: {"task_id": "aaa-111", "response": "What is your new address?"}

# Step 2 — continue the SAME conversation by passing task_id
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"123 Main St, NY 10001","channel":"web","channel_user_id":"session_jsmith","task_id":"aaa-111"}'
# Response: {"task_id": "aaa-111", ...}  ← same conversation
```

### Thread-Based Continuation (Slack-Style)

For channels with native threading (Slack, email), the gateway automatically maps threads to sessions:

```bash
# Message in a Slack thread
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"change my address","channel":"slack","channel_user_id":"U04JSMITH","thread_id":"1234567890.123"}'

# Reply in the same thread — auto-resolves to same session
curl -s -X POST http://localhost:8300/message -H 'Content-Type: application/json' \
  -d '{"text":"yes confirm that","channel":"slack","channel_user_id":"U04JSMITH","thread_id":"1234567890.123"}'
```

No need to pass `task_id` — the `thread_id` links the messages to the same session automatically.

## Troubleshooting

| Problem | What to Check |
|---------|--------------|
| "Could not load services" in the UI | The Agent Registry isn't running. Check http://localhost:8000/health |
| Chat returns an empty response | The Command Agent can't reach the AI model. Verify your Google Cloud credentials |
| An agent shows as "unavailable" | The agent's heartbeat expired. Restart the agent process |
| Docker build fails | Make sure Docker has internet access to pull base images |
| Form fields don't appear | The agent may not have registered its input schema. Check the registry at http://localhost:8000/agents |
