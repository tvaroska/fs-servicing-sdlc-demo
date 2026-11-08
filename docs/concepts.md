# Key Concepts

This guide explains the core ideas behind the FS Servicing platform in plain language. No programming knowledge required.

---

## The Problem: Why Banking Service Requests Are Broken

Most banks handle service requests the same way they did 20 years ago. A customer who needs something — an address change, a new account, a mail hold — faces a gauntlet of manual steps:

1. **Find the right channel.** Call the branch? Use the website? Send an email? Each channel has different capabilities, and none of them talk to each other.
2. **Wait.** Phone queues, email backlogs, branch lines. Simple requests that take 30 seconds to describe can take 20+ minutes to submit.
3. **Navigate forms and menus.** Even on a website, the customer has to find the right form, understand the right fields, and fill everything in correctly. One wrong dropdown and they start over.
4. **Hope it's entered correctly.** A human agent on the other end re-keys the data into an internal system. Typos, transpositions, and misheard details are common. The customer may not find out until something goes wrong weeks later.
5. **Repeat for every request.** Each request type is a separate process, often handled by a separate team. There's no shared context — if the customer mentioned something relevant in a previous call, nobody knows.

The root cause is **manual processing at every stage**: a human reads the request, a human classifies it, a human enters the data, a human routes it to the right department. Each handoff adds delay, cost, and the chance of error.

### What this costs

| Problem | Impact |
|---------|--------|
| Long wait times | Customers abandon requests or call back repeatedly, increasing volume |
| Manual data entry | Typos and errors lead to failed transactions, complaints, and rework |
| Siloed channels | A conversation started on the phone can't continue on the web — the customer restarts from scratch |
| Rigid processes | Adding a new service type requires changes across multiple systems, training for staff, and new forms in every channel |
| Inconsistent handling | Different agents interpret the same request differently, leading to unpredictable outcomes |

### How this platform addresses it

This platform replaces manual handoffs with AI agents that automate each stage:

| Manual step | What the platform does instead |
|-------------|-------------------------------|
| Customer navigates to the right form | Customer describes what they need in plain language — the AI figures out the rest |
| Human agent classifies the request | The AI reads the message and determines the request type automatically |
| Human agent extracts and re-keys data | The AI extracts structured details (address, dates, amounts) directly from the message |
| Human agent asks follow-up questions | The AI detects missing information and asks targeted questions in a natural conversation |
| Human agent routes to the right department | The AI looks up the right specialist agent and sends the request automatically |
| Manual data validation | The system validates, corrects, and enriches data before processing — for example, fixing a misspelled address and filling in a missing ZIP code |
| Each channel is a separate system | All channels feed into one platform — a customer can start on the web and continue on Slack without losing context |

The result is **faster resolution, fewer errors, and a system that's easy to extend** without retraining staff or redesigning forms.

---

## What Is This Platform?

Imagine walking into a bank branch. You tell the teller what you need — "I just moved, please update my address" — and they figure out the right department, gather the information needed, and get it done.

This platform works the same way, but digitally. Customers type what they need in everyday language, and the system handles the rest: understanding the request, asking follow-up questions if needed, and routing it to the right specialist to get it done.

The twist: instead of human tellers and department staff, the platform uses **AI agents** — small, specialized programs that each handle one type of request.

---

## Agents

An **agent** is a small, self-contained program that knows how to handle one specific type of banking request. Think of each agent as a specialist at a bank:

| Agent | What It Does | Real-World Analogy |
|-------|-------------|-------------------|
| Address Change | Updates a customer's address on file | The clerk at the records desk |
| Mail Hold | Pauses mail delivery for a period | The mail room coordinator |
| Open New Account | Opens a new checking or savings account | The new accounts officer |
| Close Account | Closes an existing account | The accounts manager |

Each agent knows exactly what information it needs (e.g., the Address Change agent needs a street, city, state, and ZIP code) and how to validate it (e.g., the Mail Hold agent checks that the end date is after the start date).

**Adding new capabilities is easy.** To support a new type of request — say, wire transfers — you deploy a new agent. The rest of the system discovers it automatically. No other part of the platform needs to change.

---

## The Command Agent (Orchestrator)

The **command agent** is the "brain" of the platform. It plays the role of the bank teller who greets the customer:

1. **Understands** what the customer is asking for (using an AI language model)
2. **Extracts** the relevant details from the customer's message
3. **Asks follow-up questions** if something is missing ("What's your new ZIP code?")
4. **Routes** the request to the right specialist agent
5. **Reports back** to the customer with the result

The command agent doesn't know how to actually process an address change or open an account — it just knows how to understand requests and find the right agent to handle them.

---

## The Agent Registry

The **agent registry** is a central directory — like a phone book for agents. When each specialist agent starts up, it registers itself: "I'm the Address Change agent, here's what I can do, and here's how to reach me."

This is what makes the platform flexible:
- **No hardcoded connections** — the command agent doesn't have a fixed list of agents. It checks the registry to see what's available.
- **Self-healing** — if an agent goes down, the registry notices (because the agent stops sending "I'm alive" signals) and stops routing requests to it. When the agent comes back, it re-registers and is available again.
- **Plug-and-play** — deploying a new agent is all it takes. The registry picks it up, the command agent discovers it, and the UI shows it as an option.

---

## Risk Levels

Not all banking requests carry the same risk. Changing your address is routine, but opening a new account is a bigger deal. The platform handles this with **risk levels**:

### Low Risk (e.g., Address Change, Mail Hold)
The system processes the request directly after understanding it. No extra confirmation step.

```
Customer: "Update my address to 123 Oak St, Springfield, IL 62701"
    -> System understands the request
    -> Extracts the address details
    -> Processes the change
    -> "Done! Your address has been updated."
```

### High Risk (e.g., Open Account, Close Account)
Before processing, the system shows the customer exactly what it's about to do and asks for explicit confirmation:

```
Customer: "I want to open a savings account with $500"
    -> System understands the request
    -> Extracts: savings account, $500 deposit
    -> Shows a confirmation form: "Please review and approve"
    -> Customer reviews, edits if needed, and clicks "Approve"
    -> Processes the request
    -> "Done! Your new account number is ACC-98765."
```

Each agent declares its own risk level. The platform applies the appropriate process automatically — no special rules need to be written for each new agent.

---

## Two Ways to Submit Requests

Customers can interact with the platform in two ways:

### 1. Free-Text Chat
Type a request in everyday language: *"I moved to 123 Oak St, please update my address."*

The AI figures out what you need, extracts the details, and handles it. If something is unclear, it asks follow-up questions in a natural conversation.

### 2. Service Forms
Pick a service from a menu and fill out a structured form. The form fields are generated automatically from what the agent needs — no one has to design forms by hand.

Form submissions skip the AI understanding step (since the data is already structured) and go straight to the specialist agent. Even high-risk services skip the confirmation step when submitted via form, because the customer is already providing explicit, structured input.

---

## Multichannel Support

Customers can reach the platform through different channels:
- **Web** (the main UI)
- **Slack**
- **Email**
- **SMS**

The **channel gateway** sits at the front door and handles all incoming messages, regardless of where they come from. It:

1. **Identifies the customer** — maps the channel-specific identity (e.g., a Slack username) to the bank's customer ID
2. **Forwards the message** to the command agent
3. **Routes the response** back to whichever channel the customer used

The key insight: the command agent doesn't know or care which channel a message came from. It just sees a stream of messages from each customer. This means a customer can start a conversation on the web and continue it on Slack — the AI remembers the context.

---

## Data Enrichment and Confirmation

Customers often provide incomplete or misspelled information. This is one of the biggest sources of errors in manual processing — a staff member either enters the data as-is (creating a bad record) or asks the customer to repeat everything from scratch (creating frustration and delay).

### The old way: reject and retry

A customer types:

> *"Move me to 742 Evrgreen Ter, Springfeld"*

In a traditional system, this goes one of two ways:

1. **Reject it.** The form says "invalid address" and the customer has to start over — but they may make the same typo again, or give up.
2. **Ask for every field one at a time.** "What's the street?" "What's the city?" "What's the state?" "What's the ZIP?" — four rounds of back-and-forth for information the customer already mostly provided.

Either way, the process is slow, and the final result still depends on the customer spelling everything correctly.

### The new way: enrich and confirm

The platform takes a different approach. When the address agent receives incomplete or suspicious input, it looks up the address automatically, corrects the spelling, fills in the missing pieces, and asks the customer to confirm — all in one step:

> **Customer:** *"Move me to 742 Evrgreen Ter, Springfeld"*
>
> **System:** *"We found this address: 742 Evergreen Ter, Springfield, IL 62704. Is this correct?"*
>
> **Customer:** *"Yes"*
>
> **System:** *"Done. Your address has been updated."*

Three messages instead of eight. No repeated questions. And the final address is validated against a real address database, not just whatever the customer typed.

### Why this matters

| | Without enrichment | With enrichment |
|---|---|---|
| Customer effort | Re-enter every field, often multiple times | Confirm once |
| Accuracy | Depends on human spelling | Validated against address database |
| Rounds of conversation | 4–6 messages | 2–3 messages |
| Bad data in the system | Common | Rare — data is validated before it's saved |

### Not just addresses

The enrichment pattern is built into the platform at the protocol level — it's not a one-off feature for addresses. Any agent can use it:

- **Mail Hold agent** — customer says "hold mail next week" → agent resolves "next week" to specific dates → confirms
- **Close Account agent** — customer gives a partial account number → agent looks up the full account → confirms before closing

Each agent decides when enrichment is needed and what source to use. The rest of the platform handles the confirmation conversation automatically.

---

## How It All Fits Together

Here's the full picture of what happens when a customer sends a request:

```
Customer sends a message
    |
    v
Channel Gateway
    - Identifies the customer
    - Forwards to the command agent
    |
    v
Command Agent (AI Orchestrator)
    - Understands the request
    - Extracts details
    - Asks follow-up questions if needed
    - Checks the Agent Registry for the right specialist
    - For high-risk requests: asks for confirmation first
    - Routes to the specialist agent
    |
    v
Specialist Agent (e.g., Address Change)
    - Validates the data
    - Enriches if needed (e.g., address lookup)
    - Processes the request
    - Returns the result
    |
    v
Command Agent
    - Formats the result
    - Sends it back through the gateway
    |
    v
Customer sees the result on their screen
```

---

## Glossary

| Term | Meaning |
|------|---------|
| **Agent** | A small program that handles one type of request (e.g., address changes) |
| **Command Agent** | The AI-powered orchestrator that understands requests and routes them |
| **Agent Registry** | The central directory where agents register themselves |
| **A2A Protocol** | The standard communication format agents use to talk to each other |
| **Risk Level** | A label (low or high) that determines whether a request needs customer confirmation |
| **Enrichment** | Automatically correcting or completing customer-provided data |
| **Channel Gateway** | The front door that accepts messages from web, Slack, email, and SMS |
| **Session** | A conversation thread between a customer and the system for one request |
| **Heartbeat** | A periodic "I'm alive" signal agents send to the registry |
