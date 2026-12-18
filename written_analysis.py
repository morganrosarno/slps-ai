"""Pure, offline contracts for a future written-description channel.

No provider, budget, file, prompt or application-route integration lives here.
"""
from copy import deepcopy

from jsonschema import Draft202012Validator

from slps_ai import ANALYSIS_SCHEMA, AnalysisError, validate_analysis


WRITTEN_LIMITATION = "Analisi basata solo sulla descrizione scritta, senza alcuna verifica visiva."


def prepare_written_situation(situation=None) -> list[dict]:
    """Return user content parts, preserving the description as untrusted data.

    The 8,000 limit counts Python Unicode characters, including whitespace.
    This does not build a request or provide prompt-injection protection.
    """
    if not isinstance(situation, str) or not situation.strip() or len(situation) > 8000:
        raise AnalysisError(
            "invalid_situation", "Descrivi la situazione in un testo non vuoto di massimo 8.000 caratteri.", 400
        )
    return [{"type": "input_text", "text": situation}]


def validate_written_analysis(data: dict, sources: list[dict]) -> dict:
    """Validate a future response against the photo schema plus text constraints.

    Sources must be the server's already validated registry whitelist. The
    existing validator removes unknown references and adds its limitations.
    Neither success nor failure mutates the caller's response or registry.
    """
    candidate = deepcopy(data)
    if not isinstance(candidate, dict) or list(Draft202012Validator(ANALYSIS_SCHEMA).iter_errors(candidate)):
        raise AnalysisError("invalid_response", "L'analisi ricevuta è incompleta o non valida. Nessun esito è stato confermato.")
    # Reject before the shared validator can normalize an invalid photo crop.
    for finding in candidate["findings"]:
        if finding["certainty"] == "visible" or finding["bbox"] is not None:
            raise AnalysisError("invalid_response", "Una descrizione scritta non fornisce evidenze visive o coordinate di immagine.")
    for question in candidate["questions"]:
        if question["critical"] and (not question["text"].strip() or not question["why"].strip()):
            raise AnalysisError("invalid_response", "Una domanda decisiva deve indicare il dato mancante e la decisione da chiarire.")
    result = validate_analysis(candidate, deepcopy(sources))
    if WRITTEN_LIMITATION not in result["limitations"]:
        result["limitations"].append(WRITTEN_LIMITATION)
    return result
