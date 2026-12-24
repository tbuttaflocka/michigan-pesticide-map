"""Plain-language explanations of EPA drinking-water violation codes.

EVERY explanation here was written from an EPA (or eCFR) page that was fetched
and read on 2026-12-23, and carries the key of that page in SOURCES. None was
written from memory. Where the page did not say enough to explain a code, the
text stays close to EPA's own label and says so, or the code has no entry and
the popup shows EPA's label alone.

Three tables, joined only by EPA's own codes:
  RULES         rule_code        -> (plain name, what the rule is for, source)
  VIOLATIONS    violation_code   -> (what the system failed to do, source)
  CONTAMINANTS  contaminant_code -> name, where it comes from and why it is
                limited, quoting EPA's regulations table.

Only contaminants that appear in a Michigan limit (MCL/MRDL) violation have an
entry in CONTAMINANTS; the ~140 others appear only in missed-test violations,
which the popup counts but never lists by contaminant.

Do not add an entry without fetching its source. Do not extend a mapping by
matching names: CONTAMINANTS is keyed on SDWIS contaminant codes chosen by hand
against the row quoted beside each one.
"""
from __future__ import annotations

import re

SOURCES = {
    "npdwr": ("EPA: National Primary Drinking Water Regulations",
              "https://www.epa.gov/ground-water-and-drinking-water/national-primary-drinking-water-regulations"),
    "rtcr": ("EPA: Revised Total Coliform Rule and Total Coliform Rule",
             "https://www.epa.gov/dwreginfo/revised-total-coliform-rule-and-total-coliform-rule"),
    "swtr": ("EPA: Surface Water Treatment Rules",
             "https://www.epa.gov/dwreginfo/surface-water-treatment-rules"),
    "gwr": ("EPA: Ground Water Rule", "https://www.epa.gov/dwreginfo/ground-water-rule"),
    "lcr": ("EPA: Lead and Copper Rule", "https://www.epa.gov/dwreginfo/lead-and-copper-rule"),
    "lcrr": ("EPA: Revised Lead and Copper Rule",
             "https://www.epa.gov/ground-water-and-drinking-water/revised-lead-and-copper-rule"),
    "dbp": ("EPA: Stage 1 and Stage 2 Disinfectants and Disinfection Byproducts Rules",
            "https://www.epa.gov/dwreginfo/stage-1-and-stage-2-disinfectants-and-disinfection-byproducts-rules"),
    "pn": ("EPA: Public Notification Rule", "https://www.epa.gov/dwreginfo/public-notification-rule"),
    "ccr": ("EPA: Consumer Confidence Reports, information for consumers",
            "https://www.epa.gov/ccr/ccr-information-consumers"),
    "chem": ("EPA: Chemical Contaminant Rules", "https://www.epa.gov/dwreginfo/chemical-contaminant-rules"),
    "rads": ("EPA: Radionuclides Rule", "https://www.epa.gov/dwreginfo/radionuclides-rule"),
    "cfr130": ("40 CFR 141.130 (Stage 1 rule, general requirements)",
               "https://www.ecfr.gov/current/title-40/section-141.130"),
    "cfr135": ("40 CFR 141.135 (control of disinfection byproduct precursors)",
               "https://www.ecfr.gov/current/title-40/section-141.135"),
    # EPA's own label for the code, from the reference table in ECHO's SDWA bulk
    # download. Used where no rule page explains the code further.
    "echo": ("EPA ECHO: SDWA data download summary and code table",
             "https://echo.epa.gov/tools/data-downloads/sdwa-download-summary"),
}

# rule_code -> (name in plain words, what the rule is for, source key)
RULES = {
    "110": ("the Total Coliform Rule",
            "This rule makes water systems test for coliform bacteria, which EPA uses as an indicator "
            "that disease-causing organisms may be in the water.", "rtcr"),
    "111": ("the Revised Total Coliform Rule",
            "This rule makes water systems test for coliform bacteria and E. coli, and find and fix the "
            "cause when results show the system may be vulnerable to contamination.", "rtcr"),
    "121": ("the Surface Water Treatment Rule",
            "This rule requires water taken from lakes and rivers to be filtered and disinfected, to "
            "reduce illness from pathogens such as Legionella, Giardia and Cryptosporidium.", "swtr"),
    "122": ("the Enhanced Surface Water Treatment Rules",
            "These rules add Cryptosporidium removal requirements for systems that filter lake or "
            "river water.", "swtr"),
    "123": ("the Long Term 2 Enhanced Surface Water Treatment Rule",
            "This rule targets additional Cryptosporidium treatment requirements at higher-risk systems "
            "that use lake or river water.", "swtr"),
    "140": ("the Ground Water Rule",
            "This rule protects against disease-causing microorganisms in systems that use groundwater, "
            "which can be contaminated by fecal waste.", "gwr"),
    "210": ("the Stage 1 Disinfection Byproducts Rule",
            "This rule limits exposure to byproducts that form when disinfectants react with naturally "
            "occurring material in the water.", "dbp"),
    "220": ("the Stage 2 Disinfection Byproducts Rule",
            "This rule tightens monitoring for two groups of disinfection byproducts, trihalomethanes "
            "and haloacetic acids.", "dbp"),
    "310": ("the chemical contaminant rules (volatile organic chemicals)",
            "These rules set limits for more than 65 chemical contaminants.", "chem"),
    "320": ("the chemical contaminant rules (synthetic organic chemicals)",
            "These rules set limits for more than 65 chemical contaminants.", "chem"),
    "331": ("the chemical contaminant rules (nitrate)",
            "These rules set limits for more than 65 chemical contaminants, including nitrate.", "chem"),
    "332": ("the Arsenic Rule",
            "EPA's arsenic standard is 10 parts per billion; it replaced an older standard of 50.", "chem"),
    "333": ("the chemical contaminant rules (inorganic chemicals)",
            "These rules set limits for more than 65 chemical contaminants.", "chem"),
    "340": ("the Radionuclides Rule",
            "EPA limits radionuclides (radioactive elements) in drinking water because amounts above "
            "the standards may cause health problems.", "rads"),
    "350": ("the Lead and Copper Rule",
            "Lead and copper get into drinking water mainly from plumbing. This rule makes systems test "
            "water at customer taps and control how corrosive their water is.", "lcr"),
    "351": ("the Lead and Copper Rule Revisions",
            "Since October 16, 2024 these revisions have required water systems to keep an inventory of "
            "service line materials and to notify people served by a known or potential lead service "
            "line.", "lcrr"),
    "410": ("the Public Notification Rule",
            "This rule makes sure consumers are told when there is a problem with their drinking "
            "water.", "pn"),
    "420": ("the Consumer Confidence Report Rule",
            "Community water systems must send customers a report on their drinking water quality each "
            "year by July 1.", "ccr"),
    # EPA's label only; no rule page exists for these two.
    "430": ("miscellaneous other rules", "", "echo"),
    "500": ("a requirement that is not a federal rule (EPA's label: Not Federally Regulated)", "", "echo"),
}

# violation_code -> (what failed, in plain words, source key)
VIOLATIONS = {
    # ---- limit violations ----
    "01": ("A single sample was above the legal limit for this contaminant.", "npdwr"),
    "02": ("The average level over the compliance period was above the legal limit for this "
           "contaminant.", "npdwr"),
    "11": ("The level of disinfectant in the water was above the maximum allowed.", "npdwr"),
    "21": ("Fecal coliform or E. coli bacteria were found. EPA calls this an acute violation because "
           "it is a direct health risk.", "rtcr"),
    "22": ("Coliform bacteria were found in more than 5 percent of the month's samples.", "rtcr"),
    "1A": ("E. coli bacteria were found in a way that breaks the legal limit. E. coli come only from "
           "human and animal fecal waste.", "rtcr"),
    # ---- treatment technique violations: a required process was not done ----
    "07": ("The system did not carry out a required treatment process. A treatment technique is a "
           "required process meant to reduce the level of a contaminant.", "npdwr"),
    "12": ("The system was not being run by a qualified operator. Federal rules require systems that "
           "add a disinfectant to be operated by qualified personnel who meet state requirements.",
           "cfr130"),
    "2A": ("The system did not carry out a required Level 1 assessment: a check for sanitary defects "
           "that is triggered when test results show the system may be vulnerable to contamination.",
           "rtcr"),
    "2B": ("The system did not carry out a required Level 2 assessment: a check for sanitary defects "
           "that is triggered when test results show the system may be vulnerable to contamination.",
           "rtcr"),
    "2C": ("The system did not fix sanitary defects found during an assessment within the required "
           "time.", "rtcr"),
    "2D": ("A seasonal water system did not complete its state-approved start-up procedures.", "rtcr"),
    "2E": ("The system did not complete its required inventory of service line materials, the list "
           "that identifies which pipes to buildings are lead.", "lcrr"),
    "37": ("The system made a treatment change without prior approval from the state.", "echo"),
    "41": ("The system did not meet a required water treatment step.", "swtr"),
    "42": ("The system did not filter its lake or river water as required.", "swtr"),
    "43": ("The water's turbidity (cloudiness) went above the allowed level in a single measurement. "
           "Turbidity is used to indicate whether filtration is working.", "npdwr"),
    "44": ("The water's turbidity (cloudiness) was above the allowed level for the month. Turbidity "
           "is used to indicate whether filtration is working.", "npdwr"),
    "45": ("The system did not correct a significant deficiency, or fecal contamination of its "
           "source water, within the required time. EPA's example of a significant deficiency is a "
           "well located near a leaking septic system.", "gwr"),
    "46": ("The system did not remove enough natural organic material before disinfecting. That "
           "material reacts with disinfectants to form byproducts.", "cfr135"),
    "57": ("The system did not complete a required study or recommendation for treatment to control "
           "corrosion.", "lcr"),
    "58": ("The system did not install or demonstrate required treatment to control corrosion.", "lcr"),
    "59": ("The system did not keep its water chemistry within the requirements for corrosion "
           "control. Lead and copper are regulated by requiring systems to control how corrosive "
           "their water is.", "npdwr"),
    "64": ("The system did not replace lead service lines as required. After high lead results a "
           "system may have to replace lead service lines under its control.", "lcr"),
    "65": ("The system did not carry out required public education about lead. When lead results are "
           "too high, the system must tell the public what steps to take to protect their health.",
           "lcr"),
    # ---- missed tests ----
    "03": ("Did not take a required routine test, or did not report the result.", "echo"),
    "04": ("Did not take a required check, repeat or confirmation sample.", "echo"),
    "19": ("Did not do required assessment monitoring of its groundwater source.", "gwr"),
    "23": ("Did not take required routine coliform bacteria samples (EPA labels this failure major).",
           "rtcr"),
    "24": ("Did not take all required routine coliform bacteria samples (EPA labels this failure "
           "minor).", "rtcr"),
    "25": ("Did not take the repeat samples required after a coliform-positive result (EPA labels "
           "this failure major).", "rtcr"),
    "26": ("Did not take all the repeat samples required after a coliform-positive result (EPA "
           "labels this failure minor).", "rtcr"),
    "27": ("Did not test for disinfection byproducts, or did not report the results.", "dbp"),
    "31": ("Did not monitor its water treatment as required.", "echo"),
    "32": ("Did not test its lake or river source water as required.", "swtr"),
    "34": ("Did not test its groundwater source as required, for example after a coliform-positive "
           "sample.", "gwr"),
    "36": ("Did not monitor its treatment of lake or river water as required.", "echo"),
    "38": ("Did not measure turbidity (cloudiness) as required. Turbidity is used to indicate whether "
           "filtration is working.", "npdwr"),
    "3A": ("Did not take required routine coliform bacteria samples.", "rtcr"),
    "3B": ("Did not take the additional routine samples required in the month after a "
           "coliform-positive sample.", "rtcr"),
    "3D": ("Coliform samples were not analyzed by a certified laboratory or with an approved "
           "method.", "rtcr"),
    "51": ("Did not do the initial round of lead and copper testing at customer taps.", "lcr"),
    "52": ("Did not do required lead and copper testing at customer taps, or did not report it.", "lcr"),
    "53": ("Did not test or report the water chemistry measurements required by the Lead and Copper "
           "Rule.", "lcr"),
    "56": ("Did not test or report lead and copper in its source water.", "lcr"),
    # ---- missed reports and notices ----
    "05": ("Did not notify the state as required.", "echo"),
    "09": ("Did not keep required records.", "echo"),
    "10": ("Did not submit a required operations report.", "echo"),
    "20": ("Did not consult the state as the Ground Water Rule requires.", "gwr"),
    "29": ("Did not submit a required filter report.", "echo"),
    "35": ("Did not submit a required disinfection byproduct monitoring plan or report.", "echo"),
    "4A": ("Did not send the state a required assessment form.", "rtcr"),
    "4B": ("Did not report coliform sample results, or a failure to sample, to the state.", "rtcr"),
    "4C": ("A seasonal system did not send the state its certification that it completed start-up "
           "procedures.", "rtcr"),
    "4D": ("Did not notify the state of an E. coli-positive sample.", "rtcr"),
    "4E": ("Did not notify the state that it had broken the E. coli limit.", "rtcr"),
    "4F": ("Did not make a required notification about an assessment violation or corrective "
           "action.", "rtcr"),
    "4G": ("Did not report required lead service line information to the state.", "lcrr"),
    "4H": ("Did not notify people served by a known or potential lead service line.", "lcrr"),
    "5A": ("There was a problem with its sample siting plan, which sets where and when coliform "
           "samples are taken.", "rtcr"),
    "66": ("Did not give consumers a required notice about lead.", "echo"),
    "71": ("Did not send customers its annual water quality report (Consumer Confidence Report).", "ccr"),
    "72": ("Its annual water quality report (Consumer Confidence Report) did not meet the "
           "requirements.", "ccr"),
    "75": ("Did not properly tell the public about another drinking-water violation.", "pn"),
    "76": ("Did not meet a public notification requirement.", "pn"),
    "77": ("Did not give the required public notice that lead results were above the action level.",
           "lcrr"),
}

_NPDWR = "npdwr"
# contaminant_code -> name, where it comes from, and EPA's stated health effects.
# "sources" and "health" quote the row named in "row" of EPA's regulations table.
CONTAMINANTS = {
    "1005": {"name": "Arsenic", "row": "Arsenic",
             "sources": "erosion of natural deposits; runoff from orchards, runoff from glass and "
                        "electronics production wastes",
             "health": "skin damage or problems with circulatory systems, and may have increased risk "
                       "of getting cancer"},
    "1040": {"name": "Nitrate", "row": "Nitrate (measured as Nitrogen)",
             "sources": "runoff from fertilizer use; leaking from septic tanks, sewage; erosion of "
                        "natural deposits",
             "health": "infants below the age of six months who drink water containing nitrate in "
                       "excess of the limit could become seriously ill and, if untreated, may die. "
                       "Symptoms include shortness of breath and blue-baby syndrome"},
    "1041": {"name": "Nitrite", "row": "Nitrite (measured as Nitrogen)",
             "sources": "runoff from fertilizer use; leaking from septic tanks, sewage; erosion of "
                        "natural deposits",
             "health": "infants below the age of six months who drink water containing nitrite in "
                       "excess of the limit could become seriously ill and, if untreated, may die. "
                       "Symptoms include shortness of breath and blue-baby syndrome"},
    "2950": {"name": "Total trihalomethanes", "row": "Total Trihalomethanes (TTHMs)",
             "sources": "byproduct of drinking water disinfection",
             "health": "liver, kidney or central nervous system problems; increased risk of cancer"},
    "2456": {"name": "Haloacetic acids", "row": "Haloacetic acids (HAA5)",
             "sources": "byproduct of drinking water disinfection",
             "health": "increased risk of cancer"},
    "4010": {"name": "Radium", "row": "Radium 226 and Radium 228 (combined)",
             "sources": "erosion of natural deposits",
             "health": "increased risk of cancer"},
    "4000": {"name": "Alpha radiation", "row": "Alpha particles",
             "sources": "erosion of natural deposits of certain minerals that are radioactive and may "
                        "emit a form of radiation known as alpha radiation",
             "health": "increased risk of cancer"},
    "2039": {"name": "Di(2-ethylhexyl) phthalate", "row": "Di(2-ethylhexyl) phthalate",
             "sources": "discharge from rubber and chemical factories",
             "health": "reproductive difficulties; liver problems; increased risk of cancer"},
    "1074": {"name": "Antimony", "row": "Antimony",
             "sources": "discharge from petroleum refineries; fire retardants; ceramics; electronics; "
                        "solder",
             "health": "increase in blood cholesterol; decrease in blood sugar"},
    "1020": {"name": "Chromium", "row": "Chromium (total)",
             "sources": "discharge from steel and pulp mills; erosion of natural deposits",
             "health": "allergic dermatitis"},
    "2946": {"name": "Ethylene dibromide", "row": "Ethylene dibromide",
             "sources": "discharge from petroleum refineries",
             "health": "problems with liver, stomach, reproductive system, or kidneys; increased risk "
                       "of cancer"},
    "2984": {"name": "Trichloroethylene", "row": "Trichloroethylene",
             "sources": "discharge from metal degreasing sites and other factories",
             "health": "liver problems; increased risk of cancer"},
    "2805": {"name": "PFOS", "row": "PFOS",
             "sources": "discharge from manufacturing and industrial chemical facilities, use of "
                        "certain consumer products, occupational exposures, and certain firefighting "
                        "activities",
             "health": "cardiovascular, immune and liver effects; increased incidence of certain "
                       "types of cancers including liver"},
    "1006": {"name": "Chloramines", "row": "Chloramines (as Cl2)",
             "sources": "water additive used to control microbes",
             "health": "eye/nose irritation; stomach discomfort, anemia"},
    "1030": {"name": "Lead", "row": "Lead",
             "sources": "corrosion of household plumbing systems; erosion of natural deposits",
             "health": "infants and children: delays in physical or mental development; adults: "
                       "kidney problems; high blood pressure"},
    # The three coliform codes share one row. EPA says coliforms are an indicator,
    # not a health threat in themselves, so there is no health-effect sentence.
    "3000": {"name": "Coliform bacteria", "row": "Total Coliforms (including fecal coliform and E. Coli)",
             "indicator": "Coliform bacteria are not a health threat in themselves; EPA uses them to "
                          "indicate whether other potentially harmful bacteria may be present."},
    "3100": {"name": "Coliform bacteria", "row": "Total Coliforms (including fecal coliform and E. Coli)",
             "indicator": "Coliform bacteria are not a health threat in themselves; EPA uses them to "
                          "indicate whether other potentially harmful bacteria may be present."},
    "8000": {"name": "Coliform bacteria and E. coli",
             "row": "Total Coliforms (including fecal coliform and E. Coli)",
             "indicator": "Coliform bacteria are not a health threat in themselves; EPA uses them to "
                          "indicate whether other potentially harmful bacteria may be present."},
}

LIMIT_CATEGORIES = ("MCL", "MRDL")


def _src(key):
    label, url = SOURCES[key]
    return {"label": label, "url": url}


def _short(text):
    """First clause of an explanation, as a title: 'Did not filter its lake or
    river water as required'. Never splits inside 'E. coli'."""
    first = re.split(r"(?<!\bE)[.:,](?:\s|$)", text, maxsplit=1)[0]
    first = re.sub(r"^(The|A seasonal water) system ", "", first)
    return first[:1].upper() + first[1:]


def violation_plain(code):
    """{'text', 'source'} for a violation code, or None when nothing is sourced."""
    v = VIOLATIONS.get(code or "")
    return {"text": v[0], "source": _src(v[1])} if v else None


def explain(violation_code, contaminant_code, rule_code, category_code):
    """Plain-language explanation of one kind of health-based violation.

    Returns {'headline', 'text', 'rule', 'sources'} or None when neither the
    violation code nor the contaminant has a sourced explanation (the caller then
    shows EPA's raw label and says no explanation is available)."""
    v = VIOLATIONS.get(violation_code or "")
    r = RULES.get(rule_code or "")
    c = CONTAMINANTS.get(contaminant_code or "")
    is_limit = category_code in LIMIT_CATEGORIES
    if not v and not (is_limit and c):
        return None
    parts, keys = [], []
    headline = None
    if v:
        parts.append(v[0])
        keys.append(v[1])
    if is_limit and c:
        headline = f"{c['name']} above the legal limit"
        if "indicator" in c:
            parts.append(c["indicator"])
        else:
            parts.append(f"{c['name']} gets into drinking water from: {c['sources']}. "
                         f"EPA's stated health effects of exposure above the limit: {c['health']}.")
        keys.append(_NPDWR)
    elif r and r[1]:
        # No contaminant in a treatment-technique violation: say what the
        # failed process is for.
        parts.append(r[1])
        keys.append(r[2])
    seen, sources = set(), []
    for k in keys:
        if k not in seen:
            seen.add(k)
            sources.append(_src(k))
    return {
        "headline": headline,
        "short": _short(v[0]) if v else None,
        "text": " ".join(parts),
        "rule": r[0] if r else None,
        "sources": sources,
    }


# ---- measured level and limit, from the violation record itself ----
# EPA's unit codes, written the way a reader expects. Only these are shown.
def _fmt(x):
    return f"{x:,.3g}" if x < 1000 else f"{x:,.0f}"


def _level_text(value, unit):
    u = (unit or "").strip().upper()
    if u == "MG/L":
        # Small values read better as parts per billion; this is unit arithmetic only.
        return f"{_fmt(value * 1000)} ppb" if value < 1 else f"{_fmt(value)} ppm"
    if u == "UG/L":
        return f"{_fmt(value)} ppb"
    if u == "NG/L":
        return f"{_fmt(value)} ppt"
    if u == "PCI/L":
        return f"{_fmt(value)} pCi/L"
    return None


def level(rows):
    """Measured result and limit for a group of limit violations.

    rows: (viol_measure, unit_of_measure, state_mcl) for each violation. A level
    is stated only when EPA's record carries BOTH a value and a unit; a limit only
    when the same record carries one and the value is above it (which confirms
    the two are in the same unit). Otherwise nothing is implied."""
    usable = [(m, u, lim) for m, u, lim in rows
              if m is not None and _level_text(m, u) is not None]
    out = {"n": len(rows), "n_with_level": len(usable), "highest": None, "limit": None}
    if not usable:
        return out
    def canon(m, u):                      # compare across MG/L and UG/L rows
        return m * 1000 if (u or "").strip().upper() == "MG/L" else m
    m, u, lim = max(usable, key=lambda t: canon(t[0], t[1]))
    out["highest"] = _level_text(m, u)
    if lim is not None and lim > 0 and m > lim:
        out["limit"] = _level_text(lim, u)
    return out
