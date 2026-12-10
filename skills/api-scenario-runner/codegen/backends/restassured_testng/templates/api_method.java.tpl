    /**
     * {api_id_list}
     * {http_method} {path_template}
     */
    public static Response {method_name}(String baseUrl, Map<String, String> headers,
                                         Map<String, Object> query, Map<String, Object> body{path_param_part}) {{
        return Api.send(baseUrl, "{http_method}", {path_expr}, headers, query, body);
    }}
