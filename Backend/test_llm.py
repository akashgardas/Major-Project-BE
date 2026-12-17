from app.services.llm_service import generate_response

response = generate_response(
    "Explain machine learning in two sentences."
)

print(response)