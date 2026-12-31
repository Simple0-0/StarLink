use super::*;

impl Incoming<'_> {
    pub(super) fn form(&self, p: &Value) -> Option<Translation> {
        if text(&p["mode"]).is_some_and(|m| m != "form") {
            return None;
        }
        let schema = &p["requestedSchema"];
        if text(&schema["type"]).is_some_and(|m| m != "object") {
            return None;
        }
        let properties = schema["properties"].as_object()?;
        if properties.is_empty() {
            return None;
        }
        let mut required = BTreeSet::new();
        if let Some(value) = schema.get("required") {
            for k in value.as_array()? {
                let k = k.as_str()?;
                if !properties.contains_key(k) {
                    return None;
                }
                required.insert(k);
            }
        }
        let mut types = HashMap::new();
        let mut questions = vec![];
        for (k, v) in properties {
            let title = text(&v["title"]).unwrap_or(k);
            let lower = format!("{k} {title}").to_lowercase();
            if matches!(
                text(&v["format"]).unwrap_or_default().to_lowercase().as_str(),
                "password" | "secret"
            ) || v["writeOnly"] == true
                || [
                    "password",
                    "passwd",
                    "secret",
                    "token",
                    "api_key",
                    "apikey",
                    "credential",
                    "private_key",
                ]
                .iter()
                .any(|w| lower.contains(w))
            {
                return None;
            }
            let (kind, source) = match text(&v["type"])? {
                "array" => (QuestionType::MultiSelect, &v["items"]),
                "string" if v.get("oneOf").is_some() || v.get("enum").is_some() => {
                    (QuestionType::SingleSelect, v)
                }
                "string" => (QuestionType::FreeText, v),
                _ => return None,
            };
            let mut choices = vec![];
            if kind != QuestionType::FreeText {
                let opts = source.get("anyOf").or_else(|| source.get("oneOf"));
                for item in opts.unwrap_or(&source["enum"]).as_array()? {
                    let value = if opts.is_some() { item.get("const")? } else { item };
                    let key = value.as_str()?;
                    if self.display(key, 128) != key {
                        return None;
                    }
                    choices.push(Choice {
                        key: key.into(),
                        label: self.display(text(&item["title"]).unwrap_or(key), 512),
                        description: self.display(text(&item["description"]).unwrap_or_default(), 1024),
                    });
                }
            }
            types.insert(k.clone(), kind);
            questions.push(Question {
                key: k.clone(),
                title: self.display(title, 2048),
                description: self.display(text(&v["description"]).unwrap_or_default(), 4096),
                kind,
                choices,
                required: required.contains(k.as_str()),
                allow_other: false,
                secret: false,
            });
        }
        Some((
            Request::UserInput(Form {
                title: self.display(text(&p["message"]).unwrap_or("原生表单用户输入"), 512),
                summary: format!("ACP 表单（{} 项）", questions.len()),
                questions,
                supports_decline: true,
                supports_cancel: true,
                allow_empty: required.is_empty(),
            }),
            Encoding::Form(types),
            Some("ask_question".into()),
        ))
    }
    pub(super) fn questions(&self, p: &Value, claude: bool) -> Option<Translation> {
        let mut titles = HashMap::new();
        let mut labels = HashMap::new();
        let mut questions = vec![];
        for (i, q) in p["questions"].as_array()?.iter().enumerate() {
            if q["isSecret"] == true {
                return None;
            }
            let title = text(&q["question"]).or_else(|| if claude { None } else { text(&q["header"]) })?;
            let key = if claude {
                if titles.values().any(|s| s == title) {
                    return None;
                }
                format!("q{}", i + 1)
            } else {
                text(&q["id"])?.to_owned()
            };
            titles.insert(key.clone(), title.to_owned());
            let mut choices = vec![];
            let mut seen = BTreeSet::new();
            for (j, c) in q["options"].as_array().into_iter().flatten().enumerate() {
                let name = text(&c["label"])?;
                let visible = self.display(name, 512);
                if !seen.insert(visible.clone()) {
                    return None;
                }
                let option = format!("o{}", j + 1);
                labels.insert((key.clone(), option.clone()), name.to_owned());
                choices.push(Choice {
                    key: option,
                    label: visible,
                    description: self.display(text(&c["description"]).unwrap_or_default(), 1024),
                })
            }
            let kind = if choices.is_empty() {
                QuestionType::FreeText
            } else if claude && q["multiSelect"] == true {
                QuestionType::MultiSelect
            } else {
                QuestionType::SingleSelect
            };
            questions.push(Question {
                key,
                title: self.display(title, 2048),
                description: self.display(text(&q["header"]).unwrap_or_default(), 4096),
                kind,
                choices,
                required: true,
                allow_other: claude || q["isOther"] == true,
                secret: false,
            });
        }
        let title = if claude {
            "Claude 请求用户输入"
        } else {
            "Codex 请求用户输入"
        };
        Some((
            Request::UserInput(Form {
                title: title.into(),
                summary: format!("共 {} 道问题", questions.len()),
                questions,
                supports_decline: claude,
                supports_cancel: true,
                allow_empty: false,
            }),
            Encoding::Questions {
                input: claude.then(|| p.clone()),
                titles,
                labels,
            },
            Some(
                if claude {
                    "AskUserQuestion"
                } else {
                    "request_user_input"
                }
                .into(),
            ),
        ))
    }
}
