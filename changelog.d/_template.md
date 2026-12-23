{% for section in sections.values() %}
{% for texts in section.values() %}
{% for text in texts %}
- {{ text }}
{% endfor %}
{% endfor %}
{% endfor %}
