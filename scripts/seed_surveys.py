""" Adds sample survey responses to the local Flask database, for showcasing the admin page.
Local:  .venv/bin/python scripts/seed_surveys.py
Server: docker compose exec web python scripts/seed_surveys.py
Safe to run twice: it does nothing if the samples are already there.
Every sample's notes start with "[sample]" so they're easy to find and delete later. """
import json, random, sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, '.')
from __init__ import app, db
from model.survey import SurveyResponse
from model.user import User
from api.survey import add_sentiment

SAMPLES = [
    ("toby", dict(fit_goals="Very Well", easy_fun="Agree", enjoy=["Games", "Puzzles"],
        easier_changes="Honestly it already feels really easy to use. Maybe bigger buttons on phones would be nice.",
        accuracy="Have a doctor or nurse review the pages every few months and show the date it was last checked.",
        features=["Body map", "Cell lab", "Online game hub"],
        motivation="Helping my little cousin understand what is happening to our grandma.",
        passion="Science, robotics, and building things that help people.",
        notes="I love the games, they make learning about cells actually fun! Great job.")),
    ("hop", dict(fit_goals="Somewhat Well", easy_fun="Somewhat Agree", enjoy=["daily check-ins"],
        easier_changes="Add a read-aloud option and let people make the text larger.",
        accuracy="Link every fact to a trusted source like the American Cancer Society.",
        features=["Body map", "Mentors", "Daily poll/check-in"],
        motivation="Making technology that anyone can use.",
        passion="Teaching and programming.",
        notes="The body map is a wonderful idea. Some pages load slowly though.")),
    ("niko", dict(fit_goals="Neutral", easy_fun="Neutral", enjoy=["custom themes (changing website style and colors)"],
        easier_changes="The menu is confusing on mobile and I got lost trying to find the games.",
        accuracy="Update the news section weekly.",
        features=["Online game hub", "Other"], features_other="Dark mode by default",
        motivation="Curiosity.",
        passion="Electricity and inventing.",
        notes="It is okay. The colors are a bit too bright for me.")),
    (None, dict(fit_goals="Very Well", easy_fun="Agree", enjoy=["Coloring pages", "Games"],
        easier_changes="More pictures and fewer long paragraphs for younger kids.",
        accuracy="Ask real oncologists to check the content.",
        features=["Cell lab", "Online game hub", "Mentors"],
        motivation="My mom had cancer and I want other kids to feel less scared.",
        passion="Art and drawing.",
        notes="This website made me feel happy and less alone. Thank you so much!")),
    (None, dict(fit_goals="Somewhat Poorly", easy_fun="Somewhat Disagree", enjoy=["Puzzles"],
        easier_changes="Too much text, and the font is hard to read. It is frustrating to navigate.",
        accuracy="Cite sources at the bottom of each page.",
        features=["Daily poll/check-in", "Body map", "Cell lab"],
        motivation="Getting into a good college.",
        passion="Biology.",
        notes="The puzzles are broken on my tablet and the layout is messy. Needs a lot of work.")),
    (None, dict(fit_goals="Very Well", easy_fun="Agree", enjoy=["Games", "daily check-ins"],
        easier_changes="Captions on videos would help deaf users.",
        accuracy="Partner with a hospital or cancer charity.",
        features=["Mentors", "Daily poll/check-in", "Online game hub"],
        motivation="Making a difference in my community.",
        passion="Volunteering and soccer.",
        notes="Amazing project, super creative and well designed. Keep it up!")),
    (None, dict(fit_goals="Somewhat Well", easy_fun="Somewhat Agree", enjoy=["Coloring pages"],
        easier_changes="A dyslexia-friendly font option (I see you have one, maybe make it easier to find).",
        accuracy="Show who wrote each article.",
        features=["Body map", "Cell lab", "Daily poll/check-in"],
        motivation="Family.",
        passion="Music and reading.",
        notes="Pretty good overall. I would add more coloring pages.")),
    (None, dict(fit_goals="Neutral", easy_fun="Neutral", enjoy=["Puzzles", "Games"],
        easier_changes="Not sure.",
        accuracy="Check it regularly.",
        features=["Online game hub", "Mentors", "Cell lab"],
        motivation="School.",
        passion="Video games.",
        notes="No other notes.")),
    (None, dict(fit_goals="Poorly", easy_fun="Disagree", enjoy=["custom themes (changing website style and colors)"],
        easier_changes="The contrast is bad and some buttons don't work with a keyboard. Very annoying.",
        accuracy="Remove anything that isn't backed by research.",
        features=["Daily poll/check-in", "Other", "Body map"], features_other="Search bar",
        motivation="Accessibility for disabled users.",
        passion="Disability advocacy.",
        notes="Disappointed with the accessibility. Screen readers struggle with the games.")),
    (None, dict(fit_goals="Very Well", easy_fun="Agree", enjoy=["daily check-ins", "Coloring pages"],
        easier_changes="Translate the site into Spanish.",
        accuracy="Have nurses review it and add a 'last updated' date.",
        features=["Mentors", "Body map", "Online game hub"],
        motivation="My little brother, who is going through treatment.",
        passion="Cooking and helping kids smile.",
        notes="My brother loves the cell lab. It's a great, kind and hopeful website.")),
    (None, dict(fit_goals="Somewhat Well", easy_fun="Agree", enjoy=["Games"],
        easier_changes="Shorter loading times.",
        accuracy="Use government health websites as sources.",
        features=["Online game hub", "Cell lab", "Body map"],
        motivation="Becoming a doctor one day.",
        passion="Medicine and basketball.",
        notes="Good work, the games are fun but a little too easy.")),
    (None, dict(fit_goals="Neutral", easy_fun="Somewhat Disagree", enjoy=["Puzzles"],
        easier_changes="Make the sign up process simpler, it asked for too much.",
        accuracy="Let users report mistakes.",
        features=["Daily poll/check-in", "Mentors", "Cell lab"],
        motivation="Learning new things.",
        passion="Photography.",
        notes="Kind of confusing at first, but it got better once I explored.")),
]

with app.app_context():
    if SurveyResponse.query.filter(SurveyResponse._answers.contains('[sample]')).first():
        print('Sample responses are already there; nothing added.')
        sys.exit(0)
    users = {u.uid: u for u in User.query.all()}
    now = datetime.now(timezone.utc)
    added = []
    for i, (uid, answers) in enumerate(SAMPLES):
        answers = dict(answers, notes="[sample] " + answers["notes"])
        r = SurveyResponse(answers, users.get(uid) if uid else None)
        r.created_at = now - timedelta(days=len(SAMPLES) - i, hours=random.randint(0, 20))
        db.session.add(r)
        added.append(r)
    db.session.commit()
    for r in added:
        s = add_sentiment(r.read())["sentiment"]
        print(r.id, r.read()["user"] or "(anonymous)", {k: v["label"] for k, v in s.items()})
    print(len(added), "sample responses added")
