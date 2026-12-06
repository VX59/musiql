from langchain_core.language_models.llms import LLM


class CustomLLM(LLM):
    def _call(self, prompt, stop: list[str] | None = None):
        import requests

        response = requests.post(
            "http://10.42.0.51:30976/chat/completions",
            json={"messages": [{"role": "user", "content": prompt}]},
        )

        return response.json()["choices"][0]["message"]["content"]

    @property
    def _llm_type(self) -> str:
        return "llama-cpp-custom"


def main():
    llm = CustomLLM()
    result = llm.invoke("")
    print(result)


if __name__ == "__main__":
    main()
