"""Small string catalog (en/ro) for fixed texts produced by agents. LLM-written text follows the request language."""
from __future__ import annotations

STRINGS = {
    'en': {
        'title': 'Vehicle diagnosis', 'codes_title': 'Detected trouble codes', 'diagnosis_title': 'Diagnosis for {key}',
        'symptoms_title': 'Diagnosis from your symptoms', 'unresolved_title': 'No forum information found',
        'sources_title': 'Sources', 'questions_title': 'Tell us about the symptoms', 'warnings_title': 'Notes',
        'causes': 'Probable causes', 'solutions': 'Suggested steps', 'confirmed_by': 'Found by {n} independent search(es)',
        'safety_critical': 'Safety-critical system: have a qualified workshop inspect it.',
        'status_ok': 'Diagnosis found', 'status_needs_input': 'More information needed',
        'status_no_solution': 'No solution found', 'status_error': 'Error',
        'no_codes': 'No trouble codes were found in the supplied CAN frames.',
        'no_solution': 'We could not find a reliable solution. Please have the vehicle inspected by a qualified workshop.',
        'unresolved_item': '{key}: {reason}',
        'disclaimer': 'Information is gathered from public forums and is not verified by the manufacturer. It may be wrong for your vehicle. Do not skip professional inspection of safety-critical systems.',
        'submit': 'Send answers',
        'reason_no_results': 'No relevant forum threads were found.',
        'reason_no_forums_configured_for_make': 'No forums are configured for this make.',
        'reason_other': 'No reliable solution could be confirmed.',
        'score_high': 'high', 'score_medium': 'medium', 'score_low': 'low',
        'q_start': 'When did the problem start, and did it begin suddenly or gradually?',
        'q_warning': 'Which warning lights are on in the instrument cluster (for example engine, ABS, battery)?',
        'q_when': 'When does it happen (cold start, accelerating, idling, braking, at speed)?',
        'q_noise': 'Do you notice unusual noises, vibrations, smells or smoke?',
        'q_repairs': 'Was any repair or maintenance done recently, or did the vehicle run out of fuel or get refuelled with the wrong fuel?',
        'q_perf': 'Has the vehicle lost power, started consuming more fuel, or entered limp mode?',
    },
    'ro': {
        'title': 'Diagnoză vehicul', 'codes_title': 'Coduri de eroare detectate', 'diagnosis_title': 'Diagnoză pentru {key}',
        'symptoms_title': 'Diagnoză pe baza simptomelor', 'unresolved_title': 'Nu s-au găsit informații pe forumuri',
        'sources_title': 'Surse', 'questions_title': 'Spune-ne despre simptome', 'warnings_title': 'Note',
        'causes': 'Cauze probabile', 'solutions': 'Pași sugerați', 'confirmed_by': 'Găsit de {n} căutare/căutări independente',
        'safety_critical': 'Sistem critic pentru siguranță: solicită inspecția unui service calificat.',
        'status_ok': 'Diagnoză găsită', 'status_needs_input': 'Sunt necesare informații suplimentare',
        'status_no_solution': 'Nu s-a găsit o soluție', 'status_error': 'Eroare',
        'no_codes': 'Nu au fost găsite coduri de eroare în cadrele CAN furnizate.',
        'no_solution': 'Nu am găsit o soluție de încredere. Te rugăm să duci vehiculul la un service calificat.',
        'unresolved_item': '{key}: {reason}',
        'disclaimer': 'Informațiile provin de pe forumuri publice și nu sunt verificate de producător. Pot fi greșite pentru vehiculul tău. Nu omite inspecția profesională a sistemelor critice pentru siguranță.',
        'submit': 'Trimite răspunsurile',
        'reason_no_results': 'Nu s-au găsit discuții relevante pe forumuri.',
        'reason_no_forums_configured_for_make': 'Nu sunt configurate forumuri pentru această marcă.',
        'reason_other': 'Nu s-a putut confirma o soluție de încredere.',
        'score_high': 'ridicată', 'score_medium': 'medie', 'score_low': 'scăzută',
        'q_start': 'Când a început problema și a apărut brusc sau treptat?',
        'q_warning': 'Ce martori de avertizare sunt aprinși pe bord (de exemplu motor, ABS, baterie)?',
        'q_when': 'Când apare (pornire la rece, accelerare, ralanti, frânare, la viteză)?',
        'q_noise': 'Observi zgomote, vibrații, mirosuri sau fum neobișnuite?',
        'q_repairs': 'S-a făcut recent vreo reparație sau revizie, sau a rămas fără combustibil ori s-a alimentat cu combustibil greșit?',
        'q_perf': 'A pierdut din putere, consumă mai mult sau a intrat în modul de avarie?',
    },
}


def t(language: str, string_id: str, /, **fmt) -> str:
    table = STRINGS.get(language, STRINGS['en'])
    text = table.get(string_id) or STRINGS["en"][string_id]
    return text.format(**fmt) if fmt else text
