package com.example.midtest.app.dto;

import lombok.Getter;
import lombok.Setter;

import javax.validation.constraints.NotNull;
import javax.validation.constraints.Size;

@Getter
@Setter
public class RefundReviewRequest {

    @NotNull(message = "审核结果不能为空")
    private Boolean approved;

    @Size(max = 200, message = "审核备注长度不能超过200")
    private String remark;
}
