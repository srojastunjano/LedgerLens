# The product is a data layer that external agents query

LedgerLens builds and maintains the databases; agents such as Claude or Codex connect to them and write the answers. We will not build a chat or report application with its own LLM, unlike the "Application" in the original diagram. Scheduled reports and alerts are a later step.

LLMs are used only while ingesting documents: searching company websites, classifying unclear tables and reading numbers in sentences. Answering questions is left to the connecting agent.
