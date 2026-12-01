import os

from typing import TypedDict
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import SystemMessage, HumanMessage
from langgraph.graph import StateGraph, START, END
from pathlib import Path
from dotenv import load_dotenv

# 1. Load environment variables
BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("GOOGLE_API_KEY")
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")

if not API_KEY:
    raise ValueError("GOOGLE_API_KEY is missing from the .env file")

# 2. Define the agent's state
class AuditState(TypedDict):
    question: str
    answer: str

# 3. Configure the Gemini model
llm = ChatGoogleGenerativeAI(
    model=MODEL_NAME,
    temperature=0,
    google_api_key=API_KEY
)

# 4. Create the agent node
def audit_agent(state: AuditState):
    question = state["question"]
    response = llm.invoke([
        SystemMessage(
            content="""
            You are an AI Digital Audit Assistant.
            Help users understand internal auditing,
            audit procedures, risk identification,
            internal controls and compliance.
            Give clear, structured and simple answers.
            Do not invent audit evidence or claim that
            an audit procedure has been completed.
            """
        ),
        HumanMessage(content=question)
    ])

    content = response.content
    if isinstance(content, list):
        answer_text = "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        )
    else:
        answer_text = str(content)

    return {
        "answer": answer_text
    }

# 5. Create the LangGraph workflow
graph_builder = StateGraph(AuditState)
graph_builder.add_node("audit_agent", audit_agent)
graph_builder.add_edge(START, "audit_agent")
graph_builder.add_edge("audit_agent", END)

# 6. Compile the graph
audit_graph = graph_builder.compile()

# 7. Function to invoke the agent
def run_audit_agent(question: str):

    result = audit_graph.invoke({
        "question": question,
        "answer": ""
    })
    return result["answer"]
