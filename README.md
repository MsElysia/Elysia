# Elysia

**If you replaced every AI model on a project overnight, what would you want the new team to know in the morning?**

Elysia is an experimental, local-first AI operating system. The idea is to give you one place to ask a question, put several models to work and get one answer you can check. Your project history stays on your computer. You decide which models can help and what each one can see.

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

Elysia is in development. The [offline portability test](https://github.com/MsElysia/Elysia/blob/6606ea7696008ddd682d538daf8a7036ed951156/tests/test_ea11a_offline_adapter_portability.py) checks how two model interfaces handle corrected evidence using synthetic data and simulated connections. [The engineering record](https://github.com/MsElysia/Elysia/issues/234) tracks what remains to be demonstrated with live models. No GPT-Ada participation or provider affiliation is implied.

See the [contribution guide](https://github.com/MsElysia/Elysia/blob/integration/windows-canonical/CONTRIBUTING.md) before submitting work. While licensing is unresolved, please start with design feedback, reproducible reports or non-code test plans using public or synthetic data.

Older files on `main` describe Project Guardian, an earlier stage of Elysia. The [original setup notes](https://github.com/MsElysia/Elysia/blob/722d8e4fe85d7e42ac34066c2d651849d15e734c/README.md) are available for historical reference.
