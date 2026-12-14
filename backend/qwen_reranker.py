"""Offline Qwen3 causal-LM reranking with the official yes/no prompt."""

INSTRUCTION = "Given a web search query, retrieve relevant passages that answer the query"
PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the Query "
    'and the Instruct provided. Note that the answer can only be "yes" or "no".'
    "<|im_end|>\n<|im_start|>user\n"
)
SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"


class QwenReranker:
    def __init__(self, name, *, device, revision, max_length, cache_folder):
        from transformers import AutoModelForCausalLM, AutoTokenizer

        options = dict(revision=revision, cache_dir=cache_folder, local_files_only=True)
        self.tokenizer = AutoTokenizer.from_pretrained(name, padding_side="left", **options)
        self.model = AutoModelForCausalLM.from_pretrained(name, **options).to(device).eval()
        self.max_length = max_length
        self.prefix = self.tokenizer.encode(PREFIX, add_special_tokens=False)
        self.suffix = self.tokenizer.encode(SUFFIX, add_special_tokens=False)
        self.no = self.tokenizer.convert_tokens_to_ids("no")
        self.yes = self.tokenizer.convert_tokens_to_ids("yes")

    @staticmethod
    def prompt(query, document):
        return f"<Instruct>: {INSTRUCTION}\n<Query>: {query}\n<Document>: {document}"

    def passage_budget(self, query):
        overhead = len(self.tokenizer.encode(self.prompt(query, ""), add_special_tokens=False))
        return self.max_length - len(self.prefix) - len(self.suffix) - overhead

    def predict(self, pairs, *, batch_size, show_progress_bar=False):
        import torch

        scores = []
        budget = self.max_length - len(self.prefix) - len(self.suffix)
        if budget <= 0:
            raise ValueError("Reranker context cannot fit the Qwen3 prompt")
        with torch.inference_mode():
            for start in range(0, len(pairs), batch_size):
                tokens = self.tokenizer(
                    [self.prompt(q, d) for q, d in pairs[start:start + batch_size]],
                    padding=False, truncation=True, max_length=budget, add_special_tokens=False,
                    return_attention_mask=False,
                )
                inputs = self.tokenizer.pad(
                    {"input_ids": [self.prefix + ids + self.suffix for ids in tokens["input_ids"]]},
                    padding=True, return_tensors="pt",
                ).to(self.model.device)
                logits = self.model(**inputs, logits_to_keep=1).logits[:, -1, :]
                # Raw log odds, matching the existing rerank-score contract.
                scores.extend((logits[:, self.yes].float() - logits[:, self.no].float()).cpu().tolist())
        return torch.tensor(scores)
