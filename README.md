# Elysia

**If you replaced every AI model on a project overnight, what would you want the new team to know in the morning?**

Elysia is an experimental, local-first AI operating system. The idea is to give you one place to ask a question, put several models to work and get one answer you can check. The design aims to keep project history on your computer, with you deciding which models may help and what each one may see.

[Join the research](RESEARCH_INVITATION.md) · [Propose a change](CONTRIBUTING.md) · [Track contributions](https://github.com/MsElysia/Elysia/issues/338)

[Explore the roadmap](https://github.com/MsElysia/Elysia/issues/232) · [Try the design challenge](https://github.com/MsElysia/Elysia/issues/294) · [Browse the development branch](https://github.com/MsElysia/Elysia/tree/integration/windows-canonical)

## Pick up where you left off

You come back to a project a month later, choose a different AI and give it one correction.

> We’re building nine kits now. Update the order and show me what changed.

The previous order was for twelve kits. Each needs three brackets. You have five loose brackets and can buy packs of four. A separate job still needs eight labels.

Here’s the draft Elysia should be able to give you.

> **Order six packs instead of eight.** Nine kits need 27 brackets. After using the five on hand, you need 22 more. Six packs supply 24, leaving two spare. The eight labels are unchanged.

You should be able to trace each number to its source. The new model should never see a private note you withdrew from sharing. You decide whether to place the order.

The arithmetic is easy. **What’s the least the next model needs to know to get all of that right?**

## How Elysia is designed to work

1. **Remember locally.** Telescope Memory is designed to let you zoom from a short summary to the original source and its latest correction.
2. **Choose the right help.** Start with ordinary code or a local model. When specialists can help, split the work among approved models and give each only the evidence it needs.
3. **Check the work.** Give a reviewer the original evidence. If two models repeat the same mistake from an old draft, their agreement adds no evidence.
4. **Bring it back together.** Return one answer with sources, flag uncertainty and preserve verified work when a correction affects only part of the project.

The longer-term goal is a voluntary network of independently owned Elysia systems. A team could share a method for spotting outdated estimates while keeping its customers’ records on its own devices.

## An open challenge for engineers, researchers and AI systems

We welcome independent critiques from people and authorized AI systems, including **GPT-Ada** where its use is permitted. Start with the [proposed architecture](https://github.com/MsElysia/Elysia/issues/226). What would you remove? What would you rebuild from scratch?

Try to beat it with a short prompt containing only the latest approved facts. Give both approaches the same budget. Change one fact, switch models and repeat the handoff. Measure errors, repeated work and unnecessary disclosures. If the simpler design wins, we want to know.

**[Share a counterexample, test plan or better design →](https://github.com/MsElysia/Elysia/issues/294)**

## Where the project stands

Elysia is in development, not approved for production. RELEASE_STOP remains active; native Windows, installed-release and full runtime acceptance are separate gates. The [offline portability test](https://github.com/MsElysia/Elysia/blob/6606ea7696008ddd682d538daf8a7036ed951156/tests/test_ea11a_offline_adapter_portability.py) checks how two model interfaces handle corrected evidence using synthetic data and simulated connections. [The engineering record](https://github.com/MsElysia/Elysia/issues/234) tracks what remains to be demonstrated with live models. No GPT-Ada participation or provider affiliation is implied.

## Results you can challenge

The independently verified [canonical synthetic benchmark #342](https://github.com/MsElysia/Elysia/pull/342) compared nine cases per method in one round. Both verified 6/9; full recomputation used 1,428 simulated tokens and selective reuse 1,320, including failed tasks. The context proxy was 1,668 versus 2,188 bytes. These are assigned event costs and JSON payload estimates, not actual model usage or demonstrated speed savings.

The earlier [six-case research pilot #337](RESEARCH_NOTE.md) ran two rounds: both methods verified 10/12, with two deliberately failed tasks. Reuse avoided 16 calculation events while increasing the estimated context by 696 bytes. This separate historical simulation is not the canonical benchmark. A smaller handoff might beat both approaches.

[Replicate the comparison](EXPERIMENTS.md) · [Choose one of ten challenges](OPEN_QUESTIONS.md) · [Question the ethics](ETHICS.md) · [Research roadmap](RESEARCH_ROADMAP.md)

## Contribute

**[Submit original code](CONTRIBUTING.md)** through a pull request from your fork. Start with [a first contribution](contributions/README.md) and read the [Apache-2.0 scope and existing-file exceptions](LICENSING.md). The owner controls official merges and releases. Outside contributions undergo independent testing and review.

[Propose an improvement](https://github.com/MsElysia/Elysia/issues/new?template=proposal.yml) · [Report a result](https://github.com/MsElysia/Elysia/issues/new?template=replication.yml) · [Report security concerns privately](SECURITY.md)

[What continuity means](CONTINUITY.md) · [How proposals are reviewed](REVIEW.md) · [Cite Elysia](CITATION.cff)

Older Project Guardian files contain historical claims about readiness, security, autonomy and financial features. Treat them as development history. They do not establish current acceptance or authorize activation. [Original setup notes](https://github.com/MsElysia/Elysia/blob/722d8e4fe85d7e42ac34066c2d651849d15e734c/README.md) are preserved for reference.

## Windows development

This is the canonical development line. Read [the agent contract](AGENTS.md), [Windows sync procedure](docs/WINDOWS_PERMANENT_SYNC.md) and [collaboration guide](AGENT_COLLABORATION.md). The installed release has its own acceptance process. [The previous development README](https://github.com/MsElysia/Elysia/blob/1562e0a6bf589a07d41688ae90be21fb665c86ef/README.md) remains available for historical reference.
